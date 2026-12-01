"""HTTP-to-DB FAR identity, registry repair, and scan contract journeys."""

from unittest.mock import patch

import pytest

from models import BnkDeployableRelease
from models.bnk_release import BnkRelease
from services.bare_metal.release_source_oci import resolve_manifest_tag
from services.bare_metal.version_profiles import BnkDeployableReleaseService
from services.release_registry_service import ReleaseRegistryService
from services.scanner.prereqs import analyze_cluster_info


def _yaml(version='2.4.3', flo='v2.30.0-0.11.8'):
    return f'releases:\n  - version: "{version}"\n    helm_charts:\n      - name: "charts/f5-lifecycle-operator"\n        version: "{flo}"\n'


def test_far_http_identity_seed_repair_and_error_recovery(client, admin_headers, sample_user, db):
    BnkDeployableReleaseService(db).seed_profiles()
    stale = db.query(BnkRelease).filter(BnkRelease.ga_label == 'BNK 2.4.1 GA').one()
    stale.flo_version_prefix, stale.notes = '2.30.1', 'obsolete 2.4.1-3.2850.1-0.0.9'
    BnkDeployableReleaseService(db).seed_profiles()
    assert stale.flo_version_prefix != '2.30.1' and '2.4.1-3.2850.1-0.0.9' not in stale.notes
    source = client.post('/api/bare-metal/release-sources', headers=admin_headers, json={'name': 'far', 'kind': 'oci'}).json()['id']
    url = f'/api/bare-metal/release-sources/{source}'
    tags = ['2.4.3-3.3175.0-0.0.671', '2.4.3-3.3175.0-0.0.700', '2.4.3-ehf-1-3.100.0-0.0.1', '2.4.3-ehf-2-3.100.0-0.0.1']
    with patch('services.release_source_service.registry_session') as registry:
        session = registry.return_value.__enter__.return_value
        session.list_tags.return_value = tags
        listed = client.get(url + '/tags', headers=admin_headers).json()['tags']
        assert all(not tag['in_catalog'] for tag in listed)
        session.last_manifest_digest = 'sha256:' + 'a' * 64
        session.pull_manifest_yaml.side_effect = lambda tag: _yaml(flo='v2.30.0-0.11.9' if tag == tags[1] else 'v2.30.0-0.11.8')
        pulled = client.post(url + '/tags:pull', headers=admin_headers, json={'tags': tags + tags[:1]})
        assert pulled.status_code == 200 and len(pulled.json()['added']) == 4 and not pulled.json()['failed']
        assert session.pull_manifest_yaml.call_count == 4
        first = db.query(BnkDeployableRelease).filter(BnkDeployableRelease.name == 'bnk-2.4.3').one()
        first.k8s_version, first.doca_version, first.feature_flags = 'operator-k8s', 'operator-doca', {'operator': True}
        db.commit()
        assert not client.post(url + '/tags:pull', headers=admin_headers, json={'tags': tags[:1]}).json()['failed']
        assert first.k8s_version == 'operator-k8s' and first.feature_flags == {'operator': True}
        session.last_manifest_digest = 'sha256:' + 'b' * 64
        assert client.post(url + '/tags:pull', headers=admin_headers, json={'tags': tags[:1]}).json()['failed']
        assert first.full_manifest['oci_manifest_digest'] == 'sha256:' + 'a' * 64
    assert client.post(url + '/sync', headers=admin_headers, json={'manifest_yaml': _yaml()}).status_code == 200
    mirror = client.post('/api/bare-metal/release-sources', headers=admin_headers, json={'name': 'mirror', 'kind': 'mirror', 'url': 'oci://example.invalid'}).json()['id']
    assert client.post(f'/api/bare-metal/release-sources/{mirror}/sync', headers=admin_headers, json={'manifest_yaml': _yaml(flo='v2.30.0-0.11.10')}).status_code == 200
    rows = db.query(BnkDeployableRelease).all()
    assert len({row.name for row in rows}) == len(rows) and first.bnk_manifest_version == tags[0]
    assert client.delete(url, headers=admin_headers).status_code == 409
    assert client.post(url + '/sync', headers=admin_headers, json={'manifest_yaml': '{invalid'}).status_code >= 400
    assert client.get(url, headers=admin_headers).json()['sync_status'] == 'error'
    assert client.post(url + '/sync', headers=admin_headers, json={'manifest_yaml': _yaml()}).status_code == 200
    for selector in ('latest', '2.4', '2.4.3'):
        assert resolve_manifest_tag(tags, selector) == tags[1]
    assert resolve_manifest_tag(tags, '2.4.3-ehf-2') == tags[3]
    assert ReleaseRegistryService(db).resolve_ga(flo_version='2.30.0-0.11.8').label == 'BNK 2.4.3 GA'


@pytest.mark.parametrize('minor,state,compatible', [(33, 'supported', True), (31, 'unsupported_old', False), (36, 'untested_new', None), (None, 'unknown', None)])
def test_scan_and_inactive_release_http_journey(client, admin_headers, sample_user, db, make_project, make_k8s_cluster, make_stack_template, minor, state, compatible):
    from models import StackInstance
    from models.bare_metal import BareMetalHost
    BnkDeployableReleaseService(db).seed_profiles()
    release = db.query(BnkDeployableRelease).filter(BnkDeployableRelease.name == 'bnk-2.4.3').one()
    project = make_project(user_id=sample_user.id)
    cluster = make_k8s_cluster(project=project, deployable_release_id=release.id)
    host = BareMetalHost(project_id=project.id, name='host', host_ip='192.0.2.1', topology='regular', version_profile_id=release.id)
    db.add(host)
    db.flush()
    stack = StackInstance(project_id=project.id, template_id=make_stack_template().id, name='release', status='pending', variables={'host': {'bare_metal_host_id': host.id}})
    db.add(stack)
    db.commit()
    info = analyze_cluster_info(cluster, {'major': '1', 'minor': str(minor), 'git_version': f'v1.{minor}.0'} if minor else None, [], [], db=db)
    envelope = {'cluster_id': cluster.id, 'cluster_name': cluster.name, 'cluster_info': info, 'prerequisites': {}, 'bnk_install': {}, 'recommendations': [], 'scan_metadata': {}, 'eks_readiness': {'ready': False}, 'release_currency': {'upgrade_recommended': True}}
    with patch('services.cluster_scanner.ClusterScanner.scan', return_value=envelope):
        response = client.post(f'/api/k8s/clusters/{cluster.id}/scan?force=true', headers=admin_headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body['cluster_info']['version_status'] == state and body['cluster_info']['bnk_241_k8s_compatible'] is compatible
    assert body['eks_readiness'] == envelope['eks_readiness'] and body['release_currency'] == envelope['release_currency']
    release.is_active = False
    db.commit()
    assert client.post(f'/api/stacks/projects/{project.id}/stacks/{stack.id}/run-deploy', headers=admin_headers, json={}).status_code == 400
    assert cluster.deployable_release_id == release.id
    from routes.k8s.clusters import _scan_cache, _scan_cache_lock
    with _scan_cache_lock:
        _scan_cache.pop(cluster.id, None)
