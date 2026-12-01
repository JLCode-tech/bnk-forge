"""Compact HTTP-to-DB catalog, execution and teardown regression journeys."""

import json
from contextlib import ExitStack, contextmanager
from datetime import datetime
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from models import BlueprintRelease, BlueprintSource, ModuleSource, ProjectModule, StackInstance, StackTemplate, Task
from services.blueprint_builtin_source_service import ensure_default_builtin_blueprint_source, sync_builtin_source
from services.blueprint_default_source_service import ensure_default_catalog_blueprint_sources
from services.blueprint_sync_service import BlueprintSyncService
from services.module_sync_service import ModuleSyncService
from services.stack_template_seed import load_templates, seed_stack_templates
from tests.component.test_blueprint_sync_service import _manifest, _source
from tests.component.test_module_multi_version import _info
from utils.catalog_lifecycle import blueprint_identity, operator_removed, set_operator_removed, source_identity


@pytest.fixture(autouse=True)
def _journey_transactions(db):
    # HTTP error handlers roll back their session; isolate each request from
    # the journey's previously committed fixture state using real savepoints.
    if not db.bind.connection.driver_connection.in_transaction:
        db.bind.exec_driver_sql('BEGIN')
    db.join_transaction_mode = 'create_savepoint'


def _sync(db, source, manifests, tmp_path):
    repo = tmp_path / 'catalog'
    repo.mkdir(exist_ok=True)
    with patch.object(BlueprintSyncService, '_clone_repository', return_value=str(repo)), patch.object(
        BlueprintSyncService, '_discover_blueprint_manifests', return_value=manifests
    ):
        return BlueprintSyncService(db).sync_git_source(source, auto_import=True, sync_related_modules=False)


@contextmanager
def _broker():
    signature = MagicMock()
    signature.apply_async.return_value = SimpleNamespace(id='synthetic-dispatch')
    with patch('services.execution.task_dispatch.dispatch_init', return_value=SimpleNamespace(id='synthetic-init')) as init, patch(
        'services.execution.task_dispatch.dispatch_destroy_signature', return_value=signature
    ):
        yield init


def test_catalog_sync_recovery_import_provenance_and_retirement(client, admin_headers, sample_user, db, tmp_path, make_module_library):
    source = _source(db)
    _sync(db, source, [('v1', _manifest())], tmp_path)
    old = db.query(BlueprintRelease).one()
    _sync(db, source, [], tmp_path)
    assert old.is_active
    repo = tmp_path / 'partial'
    (repo / 'good').mkdir(parents=True)
    (repo / 'bad').mkdir()
    (repo / 'good' / 'forge-blueprint.json').write_text(json.dumps(_manifest('2.0.0')))
    (repo / 'bad' / 'forge-blueprint.json').write_text('{broken')
    with patch.object(BlueprintSyncService, '_clone_repository', return_value=str(repo)):
        assert BlueprintSyncService(db).sync_git_source(source, auto_import=True, sync_related_modules=False)['errors']
    new = db.query(BlueprintRelease).filter(BlueprintRelease.blueprint_version == '2.0.0').one()
    assert old.is_active and not new.is_active and new.release_state == 'discovered'
    _sync(db, source, [('v2', _manifest('2.0.0'))], tmp_path)
    assert new.is_active and not old.is_active
    make_module_library(path='modules/cluster', version='2.3.0-ehf-2-3.2598.3-0.0.17', variables_schema={})
    response = client.post(f'/api/stacks/releases/{new.id}/projects', headers=admin_headers, json={'name': 'journey'})
    assert response.status_code == 200, response.text
    pid, sid = response.json()['project_id'], response.json()['stack_instance_id']
    assert client.get(f'/api/stacks/projects/{pid}/stacks/{sid}', headers=admin_headers).json()['blueprint_release_id'] == new.id
    for action in ('unimport', ''):
        url = f'/api/blueprint-catalog/releases/{new.id}' + ('/unimport' if action else '')
        assert (client.post(url, headers=admin_headers) if action else client.delete(url, headers=admin_headers)).status_code == 409
    new.is_active = False
    db.commit()
    assert client.post(f'/api/projects/{pid}/deploy-all', headers=admin_headers, json={}).status_code == 400
    assert db.query(Task).count() == 0
    old.is_active = True
    db.commit()
    assert client.post(f'/api/blueprint-catalog/releases/{old.id}/unimport', headers=admin_headers).status_code == 200
    _sync(db, source, [('v1', _manifest())], tmp_path)
    assert not old.is_active
    seed_stack_templates(db)
    retired = [s for s in load_templates() if not s.get('is_active', True)]
    assert len(retired) == 6
    rows = db.query(StackTemplate).filter(StackTemplate.slug.in_([s['slug'] for s in retired])).all()
    for row in rows:
        row.is_active = True
    db.commit()
    seed_stack_templates(db)
    assert all(not row.is_active for row in rows)
    rows[0].created_by, rows[0].name, rows[0].is_active = 'user', 'custom', True
    db.commit()
    seed_stack_templates(db)
    assert rows[0].name == 'custom' and rows[0].is_active


def test_sources_pruning_activation_and_restart_journey(client, admin_headers, sample_user, db, tmp_path, make_project_module, make_module_library):
    from services.defaults_service import seed_defaults, set_default
    from services.module_catalog_service import _ensure_official_module_source, sync_module_catalog
    from services.module_source_service import ModuleSourceService
    payload = {'name': 'official-catalog', 'source_type': 'git', 'url': 'https://example.invalid/catalog.git', 'git_ref': 'release/2.4'}
    with patch.object(ModuleSyncService, 'sync_git_source', return_value={}), patch.object(ModuleSourceService, '_auto_sync_blueprints_for_git_source', return_value=None):
        assert client.post('/api/module-sources', headers=admin_headers, json={**payload, 'auth_token': 'synthetic-value'}).status_code == 200
    source = db.query(ModuleSource).one()
    older = ModuleSource(name='older-branch', source_type='git', url=payload['url'], git_ref='release/2.3', is_active=False)
    db.add(older)
    db.flush()
    assert _ensure_official_module_source(db, clean_url=payload['url'], repo_name='catalog', repo_ref='release/2.4').id == source.id
    assert older.git_ref == 'release/2.3'
    module = make_module_library(module_source_id=source.id, path='', version='1.0.0', execution_engine='opentofu', is_official=False)
    module.path = ''
    newer = make_module_library(module_source_id=source.id, path='', version='2.0.0', execution_engine='opentofu')
    newer.path = ''
    pinned = make_project_module(library_module=module)
    db.commit()
    assert client.delete(f'/api/module-library/user-modules/{module.id}', headers=admin_headers).status_code == 409
    assert client.post(f'/api/module-sources/{source.id}/prune', headers=admin_headers, json={'keep': 1, 'delete': True}).status_code == 200
    assert db.get(type(module), module.id) is not None
    for bad in ({'version': '1.0.0'}, {'path': ''}, {'path': '', 'version': '  '}):
        assert client.post(f'/api/module-library/{module.id}/activate', headers=admin_headers, json={'is_active': True, **bad}).status_code == 422
    db.delete(pinned)
    db.commit()
    assert client.delete(f'/api/module-library/user-modules/{module.id}', headers=admin_headers).status_code == 200
    identity = (source.id, '', '1.0.0')
    assert operator_removed(db, 'module', identity)
    assert client.post(f'/api/module-sources/{source.id}/modules/activate', headers=admin_headers, json={'is_active': True, 'path': '', 'version': '1.0.0'}).status_code == 200
    assert not operator_removed(db, 'module', identity)
    newer.validation_error = 'quarantined'
    db.commit()
    assert client.post(f'/api/module-library/{newer.id}/activate', headers=admin_headers, json={'is_active': True}).status_code == 400
    bp = _source(db, name='prune-provenance')
    _sync(db, bp, [('v1', _manifest()), ('v2', _manifest('2.0.0'))], tmp_path)
    v1 = db.query(BlueprintRelease).filter(BlueprintRelease.blueprint_version == '1.0.0').one()
    pinned = make_project_module(library_module=newer, path_in_project=f'imported-blueprint/{v1.id}/module')
    db.commit()
    for force in (False, True):
        assert client.post(f'/api/blueprint-catalog/sources/{bp.id}/prune', headers=admin_headers, json={'delete': True, 'include_in_use': force}).status_code == 200
        assert db.get(BlueprintRelease, v1.id) is not None
    db.delete(pinned)
    db.commit()
    source_id, removed_identity = source.id, source_identity(source)
    assert client.delete(f'/api/module-sources/{source_id}', headers=admin_headers).status_code == 200
    assert db.get(ModuleSource, source_id) is None and operator_removed(db, 'module_source', removed_identity)
    seed_defaults(db)
    set_default(db, 'module_library.git_url', payload['url'].removesuffix('.git'))
    set_default(db, 'module_library.git_ref', 'refs/heads/release/2.4')
    with patch('services.module_catalog_service.MODULE_CATALOG_PATH', str(tmp_path)):
        assert sync_module_catalog(db, force=True)['skipped_inactive']
    with patch.object(ModuleSyncService, 'sync_git_source', return_value={}), patch.object(ModuleSourceService, '_auto_sync_blueprints_for_git_source', return_value=None):
        assert client.post('/api/module-sources', headers=admin_headers, json=payload).status_code == 200
    assert not operator_removed(db, 'module_source', removed_identity)
    defaults = ensure_default_catalog_blueprint_sources(db)
    deleted = defaults[0].id
    assert client.delete(f'/api/blueprint-catalog/sources/{deleted}', headers=admin_headers).status_code == 200
    assert deleted not in {row.id for row in ensure_default_catalog_blueprint_sources(db)}


def test_builtin_and_pack_transition_journey(db, tmp_path):
    source = ensure_default_builtin_blueprint_source(db)
    def bundled(version, active=True):
        return patch('services.blueprint_builtin_source_service._discover_builtin_manifests', return_value=[('manifest', {**_manifest(version), 'is_active': active})])
    with bundled('1.0.0', False):
        sync_builtin_source(db, source)
    with bundled('1.0.0'):
        sync_builtin_source(db, source)
    old = db.query(BlueprintRelease).one()
    assert old.is_active
    with bundled('2.0.0'):
        sync_builtin_source(db, source)
    new = db.query(BlueprintRelease).filter(BlueprintRelease.blueprint_version == '2.0.0').one()
    set_operator_removed(db, 'blueprint_release', blueprint_identity(old))
    with patch('services.blueprint_builtin_source_service._discover_builtin_manifests', return_value=[('old', _manifest()), ('new', _manifest('2.0.0'))]):
        sync_builtin_source(db, source)
    assert new.is_active
    replacement = _manifest()
    replacement['blueprint']['id'] = 'replacement'
    with patch('services.blueprint_builtin_source_service._discover_builtin_manifests', return_value=[('replacement', replacement)]):
        sync_builtin_source(db, source)
    assert not new.is_active
    ms = ModuleSource(name='packs', source_type='git', url='https://example.invalid/packs')
    db.add(ms)
    db.flush()
    svc = ModuleSyncService(db)
    svc._import_pack_module(ms, _info('1.0.0'), 'tools/roksbnkctl')
    row = ms.modules[0]
    row.is_active = False
    db.commit()
    assert svc._import_pack_module(ms, _info('1.0.0', description='changed'), 'tools/roksbnkctl') == 'conflict'
    assert not row.is_active
    repo = tmp_path / 'empty'
    repo.mkdir()
    with patch.object(svc, '_clone_repository', return_value=str(repo)), patch.object(svc, '_find_terraform_modules') as tf:
        assert svc.sync_git_source(ms)['errors']
        tf.assert_not_called()


@pytest.mark.parametrize('endpoint', ['init', 'plan', 'apply', 'deploy', 'retry', 'actions/check', 'rerun'])
def test_execution_rejection_then_teardown_journey(client, admin_headers, sample_user, db, make_project, make_module_library, make_project_module, endpoint):
    project = make_project(user_id=sample_user.id)
    source = ModuleSource(name='execution-source', source_type='git', url='https://example.invalid/execution')
    db.add(source)
    db.flush()
    lib = make_module_library(is_active=endpoint in ('apply', 'plan'), execution_engine='ssh', engine_type='ssh', module_source_id=source.id)
    source.is_active = endpoint not in ('apply', 'plan')
    template = StackTemplate(name='execution', slug='execution', is_active=True)
    db.add(template)
    db.flush()
    stack = StackInstance(project_id=project.id, template_id=template.id, name='execution', status='deployed')
    db.add(stack)
    db.flush()
    module = make_project_module(project=project, library_module=lib, status='apply_failed' if endpoint == 'retry' else 'applied', outputs={'preserved': True}, plan_output='plan', stack_instance_id=stack.id)
    status = module.status
    db.commit()
    assert client.post(f'/api/project-modules/{module.id}/{endpoint}', headers=admin_headers, json={}).status_code == 400
    db.refresh(module)
    assert module.status == status and module.outputs == {'preserved': True} and module.plan_output == 'plan'
    assert db.query(Task).count() == 0
    if endpoint == 'apply':
        from services.stack_deployment_service import StackDeploymentService
        with patch.object(StackDeploymentService, '_dispatch_first_destroy_wave_stack', return_value='destroy'):
            assert StackDeploymentService(db).destroy_stack(stack)[0]
    else:
        with patch('services.execution.task_dispatch.dispatch_destroy', return_value=SimpleNamespace(id='destroy')):
            assert client.post(f'/api/project-modules/{module.id}/destroy', headers=admin_headers, json={}).status_code == 200


def test_changed_variables_and_stackless_chain_never_publish_ghosts(client, admin_headers, sample_user, db, make_project, make_module_library, make_project_module):
    from tasks._tofu_helpers import _trigger_next_project_module
    project = make_project(user_id=sample_user.id)
    first = make_project_module(project=project, library_module=make_module_library(), status='not_initialized')
    changed = make_project_module(project=project, library_module=make_module_library(is_active=False), status='applied', deployment_order=2)
    from services.workspace_manager import WorkspaceManager
    changed.vars_hash = WorkspaceManager(db).compute_vars_hash(changed)
    project.project_variables = {'variable_defaults': {'user_ip': '192.0.2.10'}}
    db.commit()
    assert WorkspaceManager(db).vars_changed(changed)
    with _broker() as dispatch:
        response = client.post(f'/api/projects/{project.id}/deploy-all', headers=admin_headers, json={})
        assert response.status_code == 400 and db.query(Task).count() == 0
        dispatch.assert_not_called()
        first.status = 'applied'
        changed.dependencies = [first.id]
        db.commit()
        from services.module_lock import module_lock
        with module_lock(db, first.id, task_id=None):
            _trigger_next_project_module(first, db)
        db.commit()  # Real entity-lock release must not persist an orphan task.
        assert db.query(Task).count() == 0
        dispatch.assert_not_called()
    # An existing id-less queued task from an older build can also be cancelled.
    orphan = Task(project_id=project.id, module_id=changed.id, task_type='apply', status='queued')
    db.add(orphan)
    changed.status = 'applying'
    db.commit()
    assert client.post(f'/api/project-modules/{changed.id}/cancel', headers=admin_headers).status_code == 200
    assert orphan.status == 'cancelled'
    with _broker():
        assert client.post(f'/api/projects/{project.id}/destroy-all', headers=admin_headers, json={}).status_code == 200


@pytest.mark.parametrize('runtime_kind', ['ssh', 'tmos', 'ansible', 'cli', 'opentofu'])
def test_worker_init_retirement_skips_auto_apply_journey(client, admin_headers, sample_user, db, make_project, make_module_library, make_project_module, runtime_kind):
    project = make_project(user_id=sample_user.id)
    lib = make_module_library(execution_engine=runtime_kind)
    module = make_project_module(project=project, library_module=lib, status='not_initialized')
    worker = import_module(f'tasks.{runtime_kind}_tasks')
    with _broker():
        assert client.post(f'/api/projects/{project.id}/deploy-all', headers=admin_headers, json={}).status_code == 200
    task = db.query(Task).one()
    context = SimpleNamespace(path='pack')
    result = SimpleNamespace(success=True, error_message=None, error_suggestion=None)
    def retire(*args, **kwargs):
        lib.is_active = False
        db.commit()
        return (0, 'initialized') if runtime_kind == 'opentofu' else result
    with ExitStack() as mocks:
        mocks.enter_context(patch.object(worker, 'get_db_context', return_value=contextmanager(lambda: iter([db]))()))
        clock = mocks.enter_context(patch.object(worker, 'datetime'))
        clock.now.return_value = datetime.now()
        for name in ('_notify_task_started', 'create_deployment_record', 'update_project_counts'):
            mocks.enter_context(patch.object(worker, name))
        mocks.enter_context(patch.object(worker, 'check_dependencies', return_value=(True, [])))
        if runtime_kind == 'opentofu':
            runtime = mocks.enter_context(patch.object(worker, 'OpenTofuRuntime')).return_value
            runtime.prepare_persistent_workspace.return_value = '/tmp/test-workspace'
            runtime.run_init.side_effect = retire
            workspace = mocks.enter_context(patch('services.workspace_manager.WorkspaceManager')).return_value
            workspace.needs_reinit.return_value = (True, 'initial')
            workspace.is_initialized.return_value = False
            workspace.is_blueprint_eligible.return_value = False
            mocks.enter_context(patch.object(worker, 'get_cloud_credentials_env', return_value={}))
        else:
            mocks.enter_context(patch.object(worker, {'ssh': '_build_ssh_context', 'tmos': '_build_tmos_context', 'ansible': '_build_context', 'cli': '_build_cli_context'}[runtime_kind], return_value=context))
            mocks.enter_context(patch.object(worker, '_engine')).return_value.init.side_effect = retire
        outcome = getattr(worker, f'run_{runtime_kind}_init')(task.id, module.id, auto_apply=True)
    assert outcome['success'] and db.query(Task).filter(Task.task_type == 'apply').count() == 0
    assert module.status == 'initialized'
    with _broker():
        assert client.post(f'/api/projects/{project.id}/destroy-all', headers=admin_headers, json={}).status_code == 200
