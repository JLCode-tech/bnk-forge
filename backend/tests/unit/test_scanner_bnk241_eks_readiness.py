"""Unit tests for BNK 2.4.1 EKS readiness checks and 401/403 RBAC scan diagnostics."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from kubernetes.client.rest import ApiException

from services.adaptive_module_selector import AdaptiveModuleSelector
from services.scanner import ClusterScanner
from services.scanner.constants import PrerequisiteStatus
from services.scanner.fetch import fetch_scan_data
from services.scanner.prereqs import analyze_cluster_info, analyze_multus, analyze_storage
from services.scanner.recommendations import build_recommendations, resolve_enabled_prereqs


def _node(name="w1", cpu="4", memory="16Gi", arch="amd64", hp_2mi="0", role="worker"):
    return {
        "name": name,
        "roles": [role],
        "ready": True,
        "labels": {},
        "architecture": arch,
        "instance_type": "m6i.xlarge",
        "zone": "ap-southeast-2a",
        "is_hp_node": hp_2mi not in (None, "0"),
        "allocatable": {
            "cpu": cpu,
            "memory": memory,
            "hugepages_2mi": hp_2mi,
            "hugepages_1gi": None,
            "sriov_resources": {},
        },
        "capacity": {"sriov_resources": {}},
    }


class TestBnk241EksReadinessChecks:
    def test_k8s_version_compatibility_and_worker_sizing(self):
        cluster = SimpleNamespace(cloud_provider="aws", region="ap-southeast-2", context="eks", api_server="https://x.eks.amazonaws.com")
        old = analyze_cluster_info(cluster, {"git_version": "v1.30.8-eks-abc", "major": "1", "minor": "30+"}, [_node(cpu="2", memory="4Gi")], ["default"])
        assert old["bnk_241_k8s_compatible"] is False
        assert old["version_status"] == "unsupported_old"
        assert old["sizing_readiness"]["tmm_capable_nodes"] == 0

        ok = analyze_cluster_info(cluster, {"git_version": "v1.32.9-eks-abc", "major": "1", "minor": "32+"}, [_node(cpu="7910m", memory="31Gi")], ["default"])
        assert ok["bnk_241_k8s_compatible"] is True
        assert ok["version_status"] == "supported"
        assert ok["architectures"] == ["amd64"]
        assert ok["sizing_readiness"]["tmm_capable_nodes"] == 1

        recs = build_recommendations(
            {"status": "detected", "pods": {"total_running": 3}, "crd_count": 6},
            {"status": "detected", "running_pods": 1},
            {"status": "missing"},
            {"status": "missing"},
            {"status": "detected", "count": 1, "default": "gp2", "has_gp3": False},
            {"status": "detected", "crds_installed": 4, "gatewayclasses": 0, "gateways": 0},
            {"status": "not_installed"},
            cluster_info=old,
        )
        rec_ids = {r["id"] for r in recs}
        assert "bnk-k8s-version" in rec_ids
        assert "bnk-worker-sizing" in rec_ids
        assert "eks-gp3-storage" in rec_ids

    def test_multus_zero_ready_daemonset_marks_partial(self):
        crd_names = {"network-attachment-definitions.k8s.cni.cncf.io"}
        ds = [{"name": "kube-multus-ds", "namespace": "kube-system", "desired": 3, "ready": 0}]
        res = analyze_multus([], crd_names, [], ds, nads=[{"name": "ext", "namespace": "f5-operator"}])
        assert res["status"] == PrerequisiteStatus.PARTIAL
        assert res["nad_count"] == 1

    def test_eks_in_tree_gp2_without_ebs_csi_marks_partial(self):
        classes = [
            {"name": "gp2", "provisioner": "kubernetes.io/aws-ebs", "is_default": True, "reclaim_policy": "Delete", "volume_binding_mode": "WaitForFirstConsumer"}
        ]
        res = analyze_storage(classes, csi_drivers=frozenset(), provider="EKS")
        assert res["status"] == PrerequisiteStatus.PARTIAL
        assert res["has_ebs_csi_driver"] is False
        assert "ebs.csi.aws.com" in res["ebs_csi_warning"]

        ok = analyze_storage(
            [{"name": "gp3", "provisioner": "ebs.csi.aws.com", "is_default": True, "reclaim_policy": "Delete", "volume_binding_mode": "WaitForFirstConsumer"}],
            csi_drivers=frozenset({"ebs.csi.aws.com"}),
            provider="EKS",
        )
        assert ok["status"] == PrerequisiteStatus.DETECTED
        assert ok["has_gp3"] is True

    def test_hugepages_enabled_by_default_for_eks(self):
        assert "hugepages" in resolve_enabled_prereqs(None, cloud_provider="aws")
        assert "hugepages" in resolve_enabled_prereqs(None, cloud_provider="eks")
        assert "hugepages" not in resolve_enabled_prereqs(None, cloud_provider="on-prem")

    def test_adaptive_plan_bnk_241_on_eks_skips_bogus_sriov_warning(self):
        scan = {
            "cluster_id": 1,
            "cluster_name": "eks-prod",
            "cluster_info": {"distribution": "EKS", "region": "ap-southeast-2", "hp_nodes": 1, "nodes_ready": 3, "version_status": "supported"},
            "prerequisites": {
                "cert_manager": {"status": "detected", "version": "1.16.2", "pods": {"total_running": 3}},
                "multus": {"status": "detected"},
                "sriov": {"status": "missing"},
                "hugepages": {"status": "detected"},
                "storage": {"default": "gp3"},
                "gateway_api": {"status": "detected", "gatewayclasses": 0, "gateways": 0},
            },
            "bnk_install": {"status": "not_installed", "namespaces": {}},
            "platform_context": {"detected_platform_profile": "eks"},
        }
        plan = AdaptiveModuleSelector(scan).plan_for_template("f5-bnk-2.4.1")
        assert plan.is_ready is True
        assert not any("requires SR-IOV" in w for w in plan.global_warnings)


class TestScannerAuthAndRbacDiagnostics:
    def test_fetch_captures_401_and_scanner_reports_access_error_not_missing_prereqs(self, db, make_project, make_k8s_cluster):
        project = make_project()
        cluster = make_k8s_cluster(project=project, name="unmapped-eks", cloud_provider="aws", region="ap-southeast-2")
        db.commit()

        raw = {
            "reached": False,
            "auth_diagnostics": {"unauthorized": True, "forbidden_resources": [], "status_code": 401, "k8s_message": "Unauthorized"},
            "version_info": None,
            "nodes": [],
            "crds": [],
            "crd_names": set(),
            "crd_groups": set(),
            "storage_classes": [],
            "csi_drivers": frozenset(),
            "nads": [],
            "namespaces": [],
            "daemonsets": [],
            "helm_releases": [],
            "f5_tenant_pods": [],
            "f5_utils_pods": [],
            "cert_manager_pods": [],
            "kube_system_pods": [],
            "multus_pods": [],
            "cneinstances": [],
            "vlans": [],
            "gateways": [],
            "gatewayclasses": [],
            "dpf_operator_configs": [],
            "dpudevices": [],
            "dpusets": [],
            "dpuclusters": [],
            "dpuservices": [],
            "bfbs": [],
            "kamaji_pods": [],
            "kamaji_tcps": [],
            "cis_controllers": [],
            "cis_virtualservers": [],
            "cis_transportservers": [],
            "cis_ingresslinks": [],
            "cis_as3_configmaps": [],
            "cis_f5_ingresses": [],
            "openshift_routes": [],
        }

        scanner = ClusterScanner(db)
        with patch.object(scanner.k8s_service, "load_kubeconfig", return_value=MagicMock()), \
             patch.object(scanner.k8s_service, "_resolve_aws_caller_arn", return_value="arn:aws:sts::123456789012:assumed-role/SSO/user"), \
             patch("services.scanner.fetch_scan_data", return_value=raw):
            result = scanner.scan(cluster.id)

        assert result["scan_metadata"]["auth_status"] == "unauthorized"
        assert result["scan_metadata"]["auth_error"]["caller_arn"] == "arn:aws:sts::123456789012:assumed-role/SSO/user"
        assert len(result["recommendations"]) == 1
        assert result["recommendations"][0]["category"] == "access"
        assert "Access Entry" in result["recommendations"][0]["description"]

    def test_fetch_scan_data_tracks_403_partial_rbac(self):
        fake_apis = MagicMock()
        fake_apis.groups = [SimpleNamespace(name="apps")]
        with patch("services.scanner.fetch.client.ApisApi") as apis_cls, \
             patch("services.scanner.fetch.client.VersionApi") as ver_cls, \
             patch("services.scanner.fetch.client.CoreV1Api") as core_cls, \
             patch("services.scanner.fetch.client.StorageV1Api") as stor_cls, \
             patch("services.scanner.fetch.client.AppsV1Api") as apps_cls, \
             patch("services.scanner.fetch._fetch_helm_releases", return_value=[]), \
             patch("services.scanner.fetch.discover_f5_pods", return_value=([], [])):
            apis_cls.return_value.get_api_versions.return_value = fake_apis
            ver_cls.return_value.get_code.return_value = SimpleNamespace(
                major="1", minor="32", git_version="v1.32.1", platform="linux/amd64", go_version="go1.23", build_date="2026-01-01"
            )
            core_cls.return_value.list_node.side_effect = ApiException(status=403, reason="Forbidden")
            core_cls.return_value.list_namespace.return_value = SimpleNamespace(items=[SimpleNamespace(metadata=SimpleNamespace(name="default"))])
            core_cls.return_value.list_namespaced_pod.return_value = SimpleNamespace(items=[])
            core_cls.return_value.list_pod_for_all_namespaces.return_value = SimpleNamespace(items=[])
            stor_cls.return_value.list_storage_class.side_effect = ApiException(status=403, reason="Forbidden")
            stor_cls.return_value.list_csi_driver.return_value = SimpleNamespace(items=[])
            apps_cls.return_value.list_daemon_set_for_all_namespaces.return_value = SimpleNamespace(items=[])

            res = fetch_scan_data(MagicMock(), MagicMock(), 1)

        assert res["reached"] is True
        assert set(res["auth_diagnostics"]["forbidden_resources"]) == {"nodes", "storageclasses"}
        assert res["auth_diagnostics"]["status_code"] == 403
