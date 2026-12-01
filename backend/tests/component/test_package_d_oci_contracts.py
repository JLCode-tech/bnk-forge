"""Real DB + HTTP identity and scan serialization regressions for Package D."""

from unittest.mock import patch

import pytest

from models import BnkDeployableRelease
from models.bnk_release import BnkRelease
from services.bare_metal.release_source_oci import resolve_manifest_tag
from services.bare_metal.version_profiles import BnkDeployableReleaseService
from services.release_source_service import ReleaseSourceService, _is_prerelease
from services.scanner.prereqs import analyze_cluster_info
from tests.component.test_release_source_service import _make_source


def _yaml(version="2.4.3", flo="v2.30.0-0.11.8"):
    return f'releases:\n  - version: "{version}"\n    helm_charts:\n      - name: "charts/f5-lifecycle-operator"\n        version: "{flo}"\n'


def test_multiple_builds_and_ehfs_remain_distinct_and_preserve_substrate(db):
    source = _make_source(db, name="build-identities")
    tags = ["2.4.3-3.100.0-0.0.1", "2.4.3-3.100.0-0.0.2", "2.3.0-ehf-1-3.100.0-0.0.1",
            "2.3.0-ehf-1-3.100.0-0.0.2", "2.3.0-ehf-2-3.100.0-0.0.1"]
    session = patch("services.release_source_service.registry_session")
    with session as registry:
        registry.return_value.__enter__.return_value.pull_manifest_yaml.side_effect = lambda tag: _yaml(tag.split("-")[0])
        result = ReleaseSourceService(db).pull_tags(source.id, tags)
    assert not result.failed and len(result.added) == len(tags)
    rows = db.query(BnkDeployableRelease).all()
    assert len(rows) == len(tags)
    assert {r.bnk_manifest_version for r in rows} == set(tags)
    assert len({r.name for r in rows}) == len(tags)
    ga = db.query(BnkRelease).filter(BnkRelease.ga_label == "BNK 2.4.3 GA").one()
    assert all(r.bnk_release_id == ga.id for r in rows if r.bnk_manifest_version.startswith("2.4.3"))
    first = rows[0]
    host_fields = {"k8s_version": "operator-k8s", "doca_version": "operator-doca", "containerd_version": "operator-runtime",
                   "runc_version": "operator-runc", "storage_class_type": "nfs", "storage_provisioner": "operator-storage",
                   "feature_flags": {"operator": True}}
    for key, value in host_fields.items():
        setattr(first, key, value)
    first.is_active = False
    db.commit()
    with patch("services.release_source_service.registry_session") as registry:
        registry.return_value.__enter__.return_value.pull_manifest_yaml.return_value = _yaml()
        result = ReleaseSourceService(db).pull_tags(source.id, [tags[0]])
    assert not result.failed
    db.refresh(first)
    assert not first.is_active
    for key, value in host_fields.items():
        assert getattr(first, key) == value
    assert db.query(BnkDeployableRelease).count() == len(tags)


def test_canonical_placeholder_adopts_only_first_exact_build(db):
    from services.bare_metal.deployable_release_refresh import DeployableReleaseRefreshService
    service = DeployableReleaseRefreshService(db)
    service.refresh_deployable_releases_from_oci(_yaml())
    original = db.query(BnkDeployableRelease).one()
    service.refresh_deployable_releases_from_oci(_yaml(), oci_tag="2.4.3-3.100.0-0.0.1")
    service.refresh_deployable_releases_from_oci(_yaml(), oci_tag="2.4.3-3.100.0-0.0.2")
    db.flush()
    assert original.bnk_manifest_version == "2.4.3-3.100.0-0.0.1"
    assert db.query(BnkDeployableRelease).count() == 2


@pytest.mark.parametrize("inactive", ["deployable", "source", "registry"])
def test_selected_inactive_bnk_release_is_blocked_without_altering_history(db, make_project, make_stack_template, make_k8s_cluster, inactive):
    from core.errors import BadRequestError
    from models import StackInstance
    from services.stack_service import StackService

    source = _make_source(db, name="inactive-selection")
    ReleaseSourceService(db).sync_source(source.id, _yaml())
    release = db.query(BnkDeployableRelease).one()
    project = make_project()
    cluster = make_k8s_cluster(project=project, deployable_release_id=release.id)
    stack = StackInstance(project_id=project.id, template_id=make_stack_template().id, name="selection", status="deployed")
    db.add(stack)
    {"deployable": release, "source": source, "registry": release.bnk_release}[inactive].is_active = False
    db.flush()
    with pytest.raises(BadRequestError, match="inactive"):
        StackService(db).run_deploy(project.id, stack.id, deployable_release_id=release.id)
    assert cluster.deployable_release_id == release.id


def test_digest_identity_rejects_mutation_without_losing_transaction(db):
    from services.bare_metal.deployable_release_refresh import DeployableReleaseRefreshService
    service = DeployableReleaseRefreshService(db)
    digest = "sha256:" + "a" * 64
    service.refresh_deployable_releases_from_oci(_yaml(), oci_tag="2.4.3-3.100.0-0.0.1", oci_digest=digest)
    db.flush()
    row = db.query(BnkDeployableRelease).one()
    assert row.full_manifest["oci_manifest_digest"] == digest
    with pytest.raises(ValueError, match="digest changed"):
        with db.begin_nested():
            service.refresh_deployable_releases_from_oci(_yaml(), oci_tag="2.4.3-3.100.0-0.0.1",
                                                        oci_digest="sha256:" + "b" * 64)
    db.refresh(row)
    assert row.full_manifest["oci_manifest_digest"] == digest
    assert db.is_active


def test_source_scoped_tag_annotation_does_not_merge_distinct_builds(db):
    source = _make_source(db, name="annotations")
    service = ReleaseSourceService(db)
    service.sync_source(source.id, _yaml("2.4.3-3.100.0-0.0.1"))
    tags = ["2.4.3", "2.4.3-3.100.0-0.0.1", "2.4.3-3.100.0-0.0.2", "2.4.3-ehf-1-3.100.0-0.0.1"]
    with patch("services.release_source_service.registry_session") as registry:
        registry.return_value.__enter__.return_value.list_tags.return_value = tags
        result = service.list_available_tags(source.id)
    cataloged = {t.tag for t in result.tags if t.in_catalog}
    assert cataloged == set(tags[:2])
    assert not _is_prerelease(tags[3])
    assert _is_prerelease("2.4.3-alpha.1")
    assert resolve_manifest_tag(tags, "2.4.3") == tags[3]
    assert resolve_manifest_tag(tags, "2.4.3-ehf-1") == tags[3]


def test_fresh_and_upgraded_seed_registry_linking_and_notes_repair(db):
    service = BnkDeployableReleaseService(db)
    service.seed_profiles()
    db.commit()
    ga = db.query(BnkRelease).filter(BnkRelease.ga_label == "BNK 2.4.3 GA").one()
    row = db.query(BnkDeployableRelease).filter(BnkDeployableRelease.name == "bnk-2.4.3").one()
    assert row.bnk_release_id == ga.id
    old = db.query(BnkRelease).filter(BnkRelease.ga_label == "BNK 2.4.1 GA").one()
    old.notes = "historical 2.4.1-3.2850.1-0.0.9 and v2.30.1-0.0.8"
    row.k8s_version = "operator-selected"
    db.commit()
    for _ in range(2):
        service.seed_profiles()
        db.commit()
    assert "2.4.1-3.2850.1-0.0.9" not in old.notes
    assert "v2.30.1-0.0.8" not in old.notes
    assert row.k8s_version == "operator-selected"
    assert row.bnk_release_id == ga.id


@pytest.mark.parametrize("minor,state,compatible", [(33, "supported", True), (31, "unsupported_old", False),
                                                     (36, "untested_new", None), (None, "unknown", None)])
def test_http_scan_preserves_all_states_and_readiness(client, admin_headers, sample_user, db, make_k8s_cluster, make_project, minor, state, compatible):
    cluster = make_k8s_cluster(project=make_project(user_id=sample_user.id))
    info = analyze_cluster_info(cluster, {"major": "1", "minor": str(minor), "git_version": f"v1.{minor}.0"}
                                if minor is not None else None, [], [], db=db)
    assert info["version_status"] == state
    assert info["bnk_241_k8s_compatible"] is compatible
    result = {"cluster_id": cluster.id, "cluster_name": cluster.name, "cluster_info": info,
              "prerequisites": {}, "bnk_install": {}, "recommendations": [], "scan_metadata": {},
              "eks_readiness": {"ready": False, "blockers": ["test"]},
              "release_currency": {"upgrade_recommended": True, "latest_in_track": "2.4.3"}}
    with patch("services.cluster_scanner.ClusterScanner.scan", return_value=result):
        response = client.post(f"/api/k8s/clusters/{cluster.id}/scan?force=true", headers=admin_headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["cluster_info"]["version_status"] == state
    assert body["cluster_info"]["bnk_241_k8s_compatible"] is compatible
    assert body["eks_readiness"] == result["eks_readiness"]
    assert body["release_currency"] == result["release_currency"]
    # The production route caches scans across sessions; don't leak this test's
    # rolled-back cluster id into unrelated HTTP contract tests.
    from routes.k8s.clusters import _scan_cache, _scan_cache_lock

    with _scan_cache_lock:
        _scan_cache.pop(cluster.id, None)
