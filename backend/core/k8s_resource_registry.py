"""
Kubernetes resource registry for BNK-Forge.
Defines all supported Kubernetes resource types for cloud-agnostic monitoring.

Organization:
1. Core K8s resources (Pods, Services, etc.)
2. Workload resources (Deployments, StatefulSets, etc.)
3. Networking resources (Ingress, NetworkPolicy, etc.)
4. Storage resources (PV, PVC, StorageClass)
5. Config resources (ConfigMap, Secret, etc.)
6. RBAC resources (Roles, Bindings, ServiceAccounts)
7. Batch resources (Jobs, CronJobs)
8. Autoscaling resources (HPA, PDB)
9. Cluster resources (Nodes, Namespaces, CRDs)
10. Gateway API resources
11. cert-manager resources
12. F5 BNK resources
"""

from core.k8s_types import ApiGroups, K8sResourceType, ResourceCategory


def _core_resource(
    kind: str, plural: str, display_name: str, description: str, namespaced: bool = True
) -> K8sResourceType:
    """Helper for core API (v1) resources."""
    return K8sResourceType(
        api_group=ApiGroups.CORE,
        api_version="v1",
        kind=kind,
        plural=plural,
        namespaced=namespaced,
        display_name=display_name,
        description=description,
        category=ResourceCategory.CORE,
    )


def _apps_resource(kind: str, plural: str, display_name: str, description: str) -> K8sResourceType:
    """Helper for apps/v1 resources."""
    return K8sResourceType(
        api_group=ApiGroups.APPS,
        api_version="v1",
        kind=kind,
        plural=plural,
        namespaced=True,
        display_name=display_name,
        description=description,
        category=ResourceCategory.WORKLOADS,
    )


def _rbac_resource(kind: str, plural: str, display_name: str, description: str, namespaced: bool) -> K8sResourceType:
    """Helper for RBAC resources."""
    return K8sResourceType(
        api_group=ApiGroups.RBAC,
        api_version="v1",
        kind=kind,
        plural=plural,
        namespaced=namespaced,
        display_name=display_name,
        description=description,
        category=ResourceCategory.RBAC,
    )


def _gateway_resource(
    kind: str, plural: str, display_name: str, description: str, api_version: str = "v1", namespaced: bool = True
) -> K8sResourceType:
    """Helper for Gateway API resources."""
    return K8sResourceType(
        api_group=ApiGroups.GATEWAY,
        api_version=api_version,
        kind=kind,
        plural=plural,
        namespaced=namespaced,
        display_name=display_name,
        description=description,
        category=ResourceCategory.GATEWAY_API,
    )


def _f5_resource(
    kind: str,
    plural: str,
    display_name: str,
    description: str,
    namespaced: bool = True,
    api_group: str | None = None,
    api_version: str = "v1",
) -> K8sResourceType:
    """Helper for F5 BNK resources. Default API group is k8s.f5net.com (data-plane CRDs)."""
    return K8sResourceType(
        api_group=api_group or ApiGroups.F5_NET,
        api_version=api_version,
        kind=kind,
        plural=plural,
        namespaced=namespaced,
        display_name=display_name,
        description=description,
        category=ResourceCategory.F5_BNK,
    )


def _f5_gateway_resource(
    kind: str, plural: str, display_name: str, description: str, api_version: str = "v1alpha1", namespaced: bool = True
) -> K8sResourceType:
    """Helper for modern F5 Gateway API resources (gateway.k8s.f5.com)."""
    return K8sResourceType(
        api_group=ApiGroups.F5_GATEWAY,
        api_version=api_version,
        kind=kind,
        plural=plural,
        namespaced=namespaced,
        display_name=display_name,
        description=description,
        category=ResourceCategory.F5_BNK,
    )


def _gaie_resource(
    kind: str, plural: str, display_name: str, description: str, api_version: str = "v1", namespaced: bool = True
) -> K8sResourceType:
    """Helper for Gateway API Inference Extension resources (inference.networking.k8s.io)."""
    return K8sResourceType(
        api_group=ApiGroups.GAIE_INFERENCE,
        api_version=api_version,
        kind=kind,
        plural=plural,
        namespaced=namespaced,
        display_name=display_name,
        description=description,
        category=ResourceCategory.GATEWAY_API,
    )


def _certmanager_resource(
    kind: str, plural: str, display_name: str, description: str, namespaced: bool = True
) -> K8sResourceType:
    """Helper for cert-manager resources."""
    return K8sResourceType(
        api_group=ApiGroups.CERT_MANAGER,
        api_version="v1",
        kind=kind,
        plural=plural,
        namespaced=namespaced,
        display_name=display_name,
        description=description,
        category=ResourceCategory.CERT_MANAGER,
    )


# =============================================================================
# RESOURCE REGISTRY
# =============================================================================

RESOURCE_REGISTRY: dict[str, K8sResourceType] = {
    # =========================================================================
    # CORE RESOURCES (v1)
    # =========================================================================
    "pod": _core_resource("Pod", "pods", "Pod", "Kubernetes Pod"),
    "service": _core_resource("Service", "services", "Service", "Kubernetes Service"),
    "configmap": _core_resource("ConfigMap", "configmaps", "ConfigMap", "Kubernetes ConfigMap"),
    "secret": _core_resource("Secret", "secrets", "Secret", "Kubernetes Secret"),
    "serviceaccount": _core_resource(
        "ServiceAccount", "serviceaccounts", "Service Account", "Kubernetes Service Account for pod identity"
    ),
    "endpoints": _core_resource("Endpoints", "endpoints", "Endpoints", "Service endpoints (IP addresses and ports)"),
    "event": _core_resource("Event", "events", "Event", "Kubernetes cluster events"),
    "limitrange": _core_resource("LimitRange", "limitranges", "Limit Range", "Default resource limits for namespace"),
    "resourcequota": _core_resource(
        "ResourceQuota", "resourcequotas", "Resource Quota", "Resource usage limits for namespace"
    ),
    "persistentvolumeclaim": _core_resource(
        "PersistentVolumeClaim", "persistentvolumeclaims", "PVC", "Kubernetes Persistent Volume Claim"
    ),
    # Cluster-scoped core resources
    "namespace": _core_resource("Namespace", "namespaces", "Namespace", "Kubernetes Namespace", namespaced=False),
    "node": _core_resource("Node", "nodes", "Node", "Kubernetes Node", namespaced=False),
    "persistentvolume": _core_resource(
        "PersistentVolume", "persistentvolumes", "Persistent Volume", "Kubernetes Persistent Volume", namespaced=False
    ),
    # =========================================================================
    # WORKLOAD RESOURCES (apps/v1)
    # =========================================================================
    "deployment": _apps_resource("Deployment", "deployments", "Deployment", "Kubernetes Deployment"),
    "statefulset": _apps_resource("StatefulSet", "statefulsets", "StatefulSet", "Kubernetes StatefulSet"),
    "daemonset": _apps_resource("DaemonSet", "daemonsets", "DaemonSet", "Kubernetes DaemonSet"),
    "replicaset": _apps_resource("ReplicaSet", "replicasets", "ReplicaSet", "Kubernetes ReplicaSet"),
    # =========================================================================
    # NETWORKING RESOURCES
    # =========================================================================
    "ingress": K8sResourceType(
        api_group=ApiGroups.NETWORKING,
        api_version="v1",
        kind="Ingress",
        plural="ingresses",
        namespaced=True,
        display_name="Ingress",
        description="Kubernetes Ingress",
        category=ResourceCategory.NETWORKING,
    ),
    "networkpolicy": K8sResourceType(
        api_group=ApiGroups.NETWORKING,
        api_version="v1",
        kind="NetworkPolicy",
        plural="networkpolicies",
        namespaced=True,
        display_name="Network Policy",
        description="Kubernetes Network Policy for pod traffic control",
        category=ResourceCategory.NETWORKING,
    ),
    # =========================================================================
    # STORAGE RESOURCES
    # =========================================================================
    "storageclass": K8sResourceType(
        api_group=ApiGroups.STORAGE,
        api_version="v1",
        kind="StorageClass",
        plural="storageclasses",
        namespaced=False,
        display_name="Storage Class",
        description="Kubernetes Storage Class for dynamic provisioning",
        category=ResourceCategory.STORAGE,
    ),
    # =========================================================================
    # RBAC RESOURCES
    # =========================================================================
    "role": _rbac_resource("Role", "roles", "Role", "Namespace-scoped RBAC role", namespaced=True),
    "rolebinding": _rbac_resource(
        "RoleBinding", "rolebindings", "Role Binding", "Namespace-scoped RBAC role binding", namespaced=True
    ),
    "clusterrole": _rbac_resource(
        "ClusterRole", "clusterroles", "Cluster Role", "Cluster-wide RBAC role", namespaced=False
    ),
    "clusterrolebinding": _rbac_resource(
        "ClusterRoleBinding",
        "clusterrolebindings",
        "Cluster Role Binding",
        "Cluster-wide RBAC role binding",
        namespaced=False,
    ),
    # =========================================================================
    # BATCH RESOURCES
    # =========================================================================
    "job": K8sResourceType(
        api_group=ApiGroups.BATCH,
        api_version="v1",
        kind="Job",
        plural="jobs",
        namespaced=True,
        display_name="Job",
        description="Kubernetes batch Job",
        category=ResourceCategory.BATCH,
    ),
    "cronjob": K8sResourceType(
        api_group=ApiGroups.BATCH,
        api_version="v1",
        kind="CronJob",
        plural="cronjobs",
        namespaced=True,
        display_name="CronJob",
        description="Kubernetes scheduled CronJob",
        category=ResourceCategory.BATCH,
    ),
    # =========================================================================
    # AUTOSCALING & POLICY RESOURCES
    # =========================================================================
    "horizontalpodautoscaler": K8sResourceType(
        api_group=ApiGroups.AUTOSCALING,
        api_version="v2",
        kind="HorizontalPodAutoscaler",
        plural="horizontalpodautoscalers",
        namespaced=True,
        display_name="HPA",
        description="Horizontal Pod Autoscaler",
        category=ResourceCategory.AUTOSCALING,
    ),
    "poddisruptionbudget": K8sResourceType(
        api_group=ApiGroups.POLICY,
        api_version="v1",
        kind="PodDisruptionBudget",
        plural="poddisruptionbudgets",
        namespaced=True,
        display_name="Pod Disruption Budget",
        description="Pod availability during disruptions",
        category=ResourceCategory.AUTOSCALING,
    ),
    # =========================================================================
    # CLUSTER RESOURCES
    # =========================================================================
    "customresourcedefinition": K8sResourceType(
        api_group=ApiGroups.APIEXTENSIONS,
        api_version="v1",
        kind="CustomResourceDefinition",
        plural="customresourcedefinitions",
        namespaced=False,
        display_name="CRD",
        description="Custom Resource Definition",
        category=ResourceCategory.CLUSTER,
    ),
    # =========================================================================
    # GATEWAY API RESOURCES
    # =========================================================================
    "gatewayclass": _gateway_resource(
        "GatewayClass", "gatewayclasses", "Gateway Class", "Gateway API Gateway Class definition", namespaced=False
    ),
    "gateway": _gateway_resource("Gateway", "gateways", "Gateway", "Gateway API Gateway instance with listeners"),
    "httproute": _gateway_resource("HTTPRoute", "httproutes", "HTTP Route", "Gateway API HTTP routing configuration"),
    "grpcroute": _gateway_resource(
        "GRPCRoute", "grpcroutes", "GRPC Route", "Gateway API gRPC routing configuration", api_version="v1"
    ),
    "tcproute": _gateway_resource(
        "TCPRoute", "tcproutes", "TCP Route", "Gateway API TCP routing configuration", api_version="v1alpha2"
    ),
    "udproute": _gateway_resource(
        "UDPRoute", "udproutes", "UDP Route", "Gateway API UDP routing configuration", api_version="v1alpha2"
    ),
    "tlsroute": _gateway_resource(
        "TLSRoute", "tlsroutes", "TLS Route", "Gateway API TLS routing configuration", api_version="v1alpha3"
    ),
    "backendtlspolicy": _gateway_resource(
        "BackendTLSPolicy",
        "backendtlspolicies",
        "Backend TLS Policy",
        "Gateway API backend TLS verification policy",
        api_version="v1alpha3",
    ),
    "referencegrant": _gateway_resource(
        "ReferenceGrant",
        "referencegrants",
        "Reference Grant",
        "Gateway API cross-namespace reference permissions",
        api_version="v1beta1",
    ),
    # --- Gateway API Inference Extension (GAIE v1 & x-k8s) ---
    "inferencepool": _gaie_resource(
        "InferencePool",
        "inferencepools",
        "Inference Pool (GAIE)",
        "Gateway API Inference Extension target pool for LLM serving engines",
    ),
    "inferencemodelrewrite": K8sResourceType(
        api_group=ApiGroups.GAIE_X_INFERENCE,
        api_version="v1alpha2",
        kind="InferenceModelRewrite",
        plural="inferencemodelrewrites",
        namespaced=True,
        display_name="Inference Model Rewrite (GAIE)",
        description="Gateway API Inference Extension model header rewriter",
        category=ResourceCategory.GATEWAY_API,
    ),
    "inferencemodel": K8sResourceType(
        api_group=ApiGroups.GAIE_X_INFERENCE,
        api_version="v1alpha2",
        kind="InferenceModelRewrite",
        plural="inferencemodelrewrites",
        namespaced=True,
        display_name="Inference Model (GAIE)",
        description="Gateway API Inference Extension model header rewriter",
        category=ResourceCategory.GATEWAY_API,
    ),
    "inferenceobjective": K8sResourceType(
        api_group=ApiGroups.GAIE_X_INFERENCE,
        api_version="v1alpha2",
        kind="InferenceObjective",
        plural="inferenceobjectives",
        namespaced=True,
        display_name="Inference Objective (GAIE)",
        description="Gateway API Inference Extension SLO priority and traffic objective",
        category=ResourceCategory.GATEWAY_API,
    ),
    "inferencepoolimport": K8sResourceType(
        api_group=ApiGroups.GAIE_X_INFERENCE,
        api_version="v1alpha1",
        kind="InferencePoolImport",
        plural="inferencepoolimports",
        namespaced=True,
        display_name="Inference Pool Import (GAIE)",
        description="Gateway API Inference Extension multi-cluster pool import",
        category=ResourceCategory.GATEWAY_API,
    ),
    # =========================================================================
    # CERT-MANAGER RESOURCES
    # =========================================================================
    "certificate": _certmanager_resource(
        "Certificate", "certificates", "Certificate", "cert-manager Certificate resource"
    ),
    "certificaterequest": _certmanager_resource(
        "CertificateRequest", "certificaterequests", "Certificate Request", "cert-manager Certificate Request"
    ),
    "issuer": _certmanager_resource("Issuer", "issuers", "Issuer", "cert-manager namespace-scoped Issuer"),
    "clusterissuer": _certmanager_resource(
        "ClusterIssuer", "clusterissuers", "Cluster Issuer", "cert-manager cluster-wide Issuer", namespaced=False
    ),
    # =========================================================================
    # MULTUS CNI RESOURCES
    # =========================================================================
    "networkattachmentdefinition": K8sResourceType(
        api_group=ApiGroups.MULTUS,
        api_version="v1",
        kind="NetworkAttachmentDefinition",
        plural="network-attachment-definitions",
        namespaced=True,
        display_name="Network Attachment",
        description="Multus CNI network attachment definition",
        category=ResourceCategory.NETWORKING,
    ),
    # =========================================================================
    # F5 BNK RESOURCES — Data-plane CRDs (k8s.f5net.com)
    # These are created by crd-installer and have HYPHENATED plural names.
    # =========================================================================
    # --- Security ---
    "f5bigfwpolicy": _f5_resource(
        "F5BigFwPolicy",
        "f5-big-fw-policies",
        "F5 Firewall Policy",
        "F5 BIG-IP firewall policy for ingress/egress traffic control",
    ),
    "f5bigfwrulelist": _f5_resource(
        "F5BigFwRulelist",
        "f5-big-fw-rulelists",
        "F5 Firewall Rule List",
        "F5 BIG-IP firewall rule list (reusable set of rules referenced by policies)",
    ),
    "bnksecpolicy": K8sResourceType(
        api_group=ApiGroups.F5_GATEWAY_NET,
        api_version="v1alpha1",
        kind="BNKSecPolicy",
        plural="bnksecpolicies",
        namespaced=True,
        display_name="BNK Security Policy",
        description="F5 BNK security policy for Gateway API integration",
        category=ResourceCategory.F5_BNK,
    ),
    "bnknetpolicy": K8sResourceType(
        api_group=ApiGroups.F5_GATEWAY_NET,
        api_version="v1alpha1",
        kind="BNKNetPolicy",
        plural="bnknetpolicies",
        namespaced=True,
        display_name="BNK Network Policy",
        description="F5 BNK general extensions for Gateway API (iRules, TCPSettings, HSL logging)",
        category=ResourceCategory.F5_BNK,
    ),
    "f5bigddosglobal": _f5_resource(
        "F5BigDdosGlobal",
        "f5-big-ddos-globals",
        "F5 DDoS Protection",
        "Global DDoS protection configuration for traffic scrubbing",
    ),
    "f5bigcneaddresslist": _f5_resource(
        "F5BigCneAddresslist",
        "f5-big-cne-addresslists",
        "F5 CNE Address List",
        "Address list for firewall rules and policies",
    ),
    "f5bigcneportlist": _f5_resource(
        "F5BigCnePortlist", "f5-big-cne-portlists", "F5 CNE Port List", "Port list for firewall rules and policies"
    ),
    # --- Networking ---
    "f5spkvlan": _f5_resource(
        "F5SPKVlan", "f5-spk-vlans", "F5 VLAN", "TMM interface configuration: VLANs, Self IPs, MTU sizes"
    ),
    "f5spkstaticroute": _f5_resource(
        "F5SPKStaticRoute",
        "f5-spk-staticroutes",
        "F5 Static Route",
        "Static routing table management for Traffic Management Microkernel",
    ),
    "f5spksnatpool": _f5_resource(
        "F5SPKSnatpool", "f5-spk-snatpools", "F5 SNAT Pool", "F5 BNK SNAT pool for source address translation"
    ),
    "f5spkegress": _f5_resource(
        "F5SPKEgress",
        "f5-spk-egresses",
        "F5 Egress Config",
        "F5 BNK egress configuration for outbound traffic",
        api_version="v3",
    ),
    "f5bigcneirule": _f5_resource(
        "F5BigCneIrule", "f5-big-cne-irules", "F5 iRule", "F5 BNK iRule for custom traffic manipulation logic (TCL)"
    ),
    "f5spkglobaloptions": _f5_resource(
        "F5SPKGlobalOptions",
        "f5-spk-global-optionses",
        "F5 Global Options",
        "Global configuration options for crypto hardware acceleration on DPU",
    ),
    "f5bigglobaloptions": K8sResourceType(
        api_group=ApiGroups.F5_NET,
        api_version="v1",
        kind="F5BigGlobalOptions",
        plural="f5-big-global-optionses",
        namespaced=True,
        display_name="F5 Global Options",
        description="Global configuration options for crypto hardware acceleration on DPU",
        category=ResourceCategory.CONFIG,
    ),
    "license": _f5_resource(
        "License",
        "licenses",
        "F5 License",
        "F5 BIG-IP Next CWC license resource",
    ),
    # --- BGP / Routing & Overlay ---
    "globalroutingconfig": K8sResourceType(
        api_group=ApiGroups.F5_ROUTING,
        api_version="v1",
        kind="GlobalRoutingConfig",
        plural="globalroutingconfigs",
        namespaced=True,
        display_name="Global Routing Config",
        description="Global BGP / ZebOS dynamic routing configuration",
        category=ResourceCategory.F5_BNK,
    ),
    "routingconfig": K8sResourceType(
        api_group=ApiGroups.F5_ROUTING,
        api_version="v1",
        kind="RoutingConfig",
        plural="routingconfigs",
        namespaced=True,
        display_name="Routing Config",
        description="BGP / dynamic routing neighbor and prefix configuration",
        category=ResourceCategory.F5_BNK,
    ),
    "routingtemplate": K8sResourceType(
        api_group=ApiGroups.F5_ROUTING,
        api_version="v1",
        kind="RoutingTemplate",
        plural="routingtemplates",
        namespaced=True,
        display_name="Routing Template",
        description="Reusable BGP / ZebOS routing configuration template",
        category=ResourceCategory.F5_BNK,
    ),
    "vrf": _f5_resource("Vrf", "vrfs", "F5 VRF", "Virtual Routing and Forwarding isolation domain"),
    "vxlan": _f5_resource("F5SPKVxlan", "f5-spk-vxlans", "F5 VXLAN", "VXLAN overlay tunnel profile"),
    "gretunnel": _f5_resource(
        "F5BigGreTunnel", "f5-big-gre-tunnels", "F5 GRE Tunnel", "GRE encapsulation tunnel endpoint"
    ),
    # --- L4/L7, TLS Settings & VirtualServer (k8s.f5net.com/v1) ---
    "f5bigclientsslsetting": _f5_resource(
        "F5BigClientsslSetting", "f5-big-clientssl-settings", "F5 Client SSL Setting", "Client-side TLS/mTLS profile"
    ),
    "f5bigserversslsetting": _f5_resource(
        "F5BigServersslSetting", "f5-big-serverssl-settings", "F5 Server SSL Setting", "Backend server TLS profile"
    ),
    "f5bighttpsetting": _f5_resource(
        "F5BigHttpSetting", "f5-big-http-settings", "F5 HTTP Setting", "HTTP protocol profile settings"
    ),
    "f5bigtcpsetting": _f5_resource(
        "F5BigTcpSetting", "f5-big-tcp-settings", "F5 TCP Setting", "TCP stack optimization profile settings"
    ),
    "f5bighttp2setting": _f5_resource(
        "F5BigHttp2Setting", "f5-big-http2-settings", "F5 HTTP/2 Setting", "HTTP/2 multiplexing profile settings"
    ),
    "f5bigfastl4setting": _f5_resource(
        "F5BigFastl4Setting", "f5-big-fastl4-settings", "F5 FastL4 Setting", "Hardware-accelerated FastL4 profile"
    ),
    "f5bigudpsetting": _f5_resource(
        "F5BigUdpSetting", "f5-big-udp-settings", "F5 UDP Setting", "UDP datagram profile settings"
    ),
    "f5virtualserver": _f5_resource(
        "F5VirtualServer", "f5-virtualservers", "F5 Virtual Server", "BIG-IP Next native L4/L7 VirtualServer"
    ),
    "f5pool": _f5_resource("Pool", "pools", "F5 Pool", "BIG-IP Next native upstream service pool"),
    # --- Zero-Trust Access / OAuth / JWT / SAML ---
    "accesspolicymanagement": K8sResourceType(
        api_group=ApiGroups.F5_K8S,
        api_version="v1",
        kind="AccessPolicyManagement",
        plural="accesspolicymanagements",
        namespaced=True,
        display_name="Access Policy Management",
        description="FLO-managed Zero-Trust Access Policy Management engine",
        category=ResourceCategory.F5_BNK,
    ),
    "f5bigaccessprofile": K8sResourceType(
        api_group=ApiGroups.F5_ACCESS,
        api_version="v1alpha1",
        kind="F5BigAccessProfile",
        plural="f5bigaccessprofiles",
        namespaced=True,
        display_name="F5 Access Profile",
        description="Zero-trust per-session and per-request access profile",
        category=ResourceCategory.F5_BNK,
    ),
    "f5bigaccessaccesspolicy": K8sResourceType(
        api_group=ApiGroups.F5_ACCESS,
        api_version="v1alpha1",
        kind="F5BigAccessAccessPolicy",
        plural="f5bigaccessaccesspolicies",
        namespaced=True,
        display_name="F5 Access Policy",
        description="Zero-trust authentication and authorization policy flow",
        category=ResourceCategory.F5_BNK,
    ),
    "f5bigaccessoauthserver": K8sResourceType(
        api_group=ApiGroups.F5_ACCESS,
        api_version="v1alpha1",
        kind="F5BigAccessOauthServer",
        plural="f5bigaccessoauthservers",
        namespaced=True,
        display_name="F5 Access OAuth Server",
        description="OAuth 2.0 / OIDC authorization server configuration",
        category=ResourceCategory.F5_BNK,
    ),
    "f5bigaccessoauthprovider": K8sResourceType(
        api_group=ApiGroups.F5_ACCESS,
        api_version="v1alpha1",
        kind="F5BigAccessOauthProvider",
        plural="f5bigaccessoauthproviders",
        namespaced=True,
        display_name="F5 Access OAuth Provider",
        description="External OAuth 2.0 / OIDC identity provider configuration",
        category=ResourceCategory.F5_BNK,
    ),
    "f5bigaccessjwtconfig": K8sResourceType(
        api_group=ApiGroups.F5_ACCESS,
        api_version="v1alpha1",
        kind="F5BigAccessJwtConfig",
        plural="f5bigaccessjwtconfigs",
        namespaced=True,
        display_name="F5 Access JWT Config",
        description="JWT token verification and claims validation policy",
        category=ResourceCategory.F5_BNK,
    ),
    "f5bigaccesssamlserver": K8sResourceType(
        api_group=ApiGroups.F5_ACCESS,
        api_version="v1alpha1",
        kind="F5BigAccessSamlServer",
        plural="f5bigaccesssamlservers",
        namespaced=True,
        display_name="F5 Access SAML Server",
        description="SAML 2.0 Service Provider / IdP federation server",
        category=ResourceCategory.F5_BNK,
    ),
    "f5bigoauthjwkconfig": _f5_resource(
        "F5BigOauthJwkConfig",
        "f5-big-oauth-jwk-configs",
        "F5 OAuth JWK Config",
        "JSON Web Key (JWK) signing key configuration for OAuth/JWT verification",
    ),
    # --- Logging & Telemetry ---
    "f5bigloghslpub": _f5_resource(
        "F5BigLogHslpub",
        "f5-big-log-hslpubs",
        "F5 HSL Publisher",
        "High-Speed Logging (HSL) publisher configuration",
        api_version="v2",
    ),
    "f5biglogprofile": _f5_resource(
        "F5BigLogProfile",
        "f5-big-log-profiles",
        "F5 Log Profile",
        "F5 BNK log profile configuration for traffic logging",
        api_version="v2",
    ),
    "f5bigpersistenceprofile": _f5_resource(
        "F5BigPersistenceProfile",
        "f5-big-persistence-profiles",
        "F5 Persistence Profile",
        "Traffic persistence profile including Model Context Protocol (MCP) and Cookie/Source persistence",
        api_version="v1",
    ),
    # --- Gateway extensions (legacy <=2.3: gateway.k8s.f5net.com) ---
    "f5bnkgateway": _f5_resource(
        "F5BnkGateway",
        "f5-bnkgateways",
        "F5 BNK Gateway (IPAM)",
        "F5 BNK Gateway for IPAM-based IP address management on Gateway API",
    ),
    "l4route": K8sResourceType(
        api_group=ApiGroups.F5_GATEWAY_NET,
        api_version="v1",
        kind="L4Route",
        plural="l4routes",
        namespaced=True,
        display_name="L4 Route",
        description="F5 BNK Layer 4 route for TCP/UDP traffic (gateway.k8s.f5net.com)",
        category=ResourceCategory.F5_BNK,
    ),
    # =========================================================================
    # F5 BNK RESOURCES — Modern Gateway & Underlay CRDs (gateway.k8s.f5.com)
    # Introduced in BNK 2.4.0 GA: Infra, GatewaySettings, EgressGateway, Policies
    # =========================================================================
    "infra": _f5_gateway_resource(
        "Infra",
        "infras",
        "F5 Infra Underlay",
        "Consolidated underlay infrastructure: IPAM pools, network attachments, VRFs, VLANs, and static routes",
    ),
    "gatewaysettings": _f5_gateway_resource(
        "GatewaySettings",
        "gatewaysettings",
        "F5 Gateway Settings",
        "Tenant-level Gateway settings: SNAT pools, listener networks, and egress configs",
    ),
    "egressgateway": _f5_gateway_resource(
        "EgressGateway",
        "egressgateways",
        "F5 Egress Gateway",
        "Outbound pod traffic steering with isolated SNAT and VRF pathing",
    ),
    "secpolicy": _f5_gateway_resource(
        "SecPolicy", "secpolicies", "F5 Security Policy", "F5 BNK firewall and security policy attachment for Gateways"
    ),
    "netpolicy": _f5_gateway_resource(
        "NetPolicy",
        "netpolicies",
        "F5 Network Policy",
        "F5 BNK network extensions (iRules, persistence profiles, TCP settings)",
    ),
    "apppolicy": _f5_gateway_resource(
        "AppPolicy",
        "apppolicies",
        "F5 App Policy",
        "F5 BNK application policy binding extension profiles (AIGatewayProfile) to Gateway listeners",
    ),
    # Same kind as the legacy l4route, so a distinct key.
    "l4route_24": _f5_gateway_resource(
        "L4Route",
        "l4routes",
        "L4 Route",
        "F5 BNK Layer 4 route for TCP/UDP traffic (gateway.k8s.f5.com)",
        api_version="v1",
    ),
    # =========================================================================
    # F5 BNK RESOURCES — FLO-managed CRDs (k8s.f5.com)
    # These are created by FLO itself and manage the operator lifecycle.
    # =========================================================================
    "cneinstance": K8sResourceType(
        api_group=ApiGroups.F5_K8S,
        api_version="v1",
        kind="CNEInstance",
        plural="cneinstances",
        namespaced=True,
        display_name="CNE Instance",
        description="Cloud Native Engine instance configuration",
        category=ResourceCategory.F5_BNK,
    ),
    "cnemanifest": K8sResourceType(
        api_group=ApiGroups.F5_K8S,
        api_version="v1",
        kind="CNEManifest",
        plural="cnemanifests",
        namespaced=False,
        display_name="CNE Manifest",
        description="Cluster-scoped BNK release Bill of Materials (Helm charts and container images)",
        category=ResourceCategory.F5_BNK,
    ),
    # --- AI/ML, LLM Gateway & Telemetry (inference.k8s.f5.com, k8s.f5.com & metrics.f5.com) ---
    "aitenant": K8sResourceType(
        api_group=ApiGroups.F5_INFERENCE,
        api_version="v1alpha1",
        kind="AITenant",
        plural="aitenants",
        namespaced=False,
        display_name="F5 AI Tenant",
        description="Cluster-scoped multi-tenant boundary for AI Gateway providers, models, and governance",
        category=ResourceCategory.AI_GATEWAY,
    ),
    "aicredential": K8sResourceType(
        api_group=ApiGroups.F5_INFERENCE,
        api_version="v1alpha1",
        kind="AICredential",
        plural="aicredentials",
        namespaced=True,
        display_name="F5 AI Credential",
        description="Secret-backed API key reference for AI Gateway upstream providers",
        category=ResourceCategory.AI_GATEWAY,
    ),
    "aiprovider": K8sResourceType(
        api_group=ApiGroups.F5_INFERENCE,
        api_version="v1alpha1",
        kind="AIProvider",
        plural="aiproviders",
        namespaced=True,
        display_name="F5 AI Provider",
        description="LLM vendor endpoint definition (OpenAI, Anthropic, AzureOpenAI, AzureFoundry, Bedrock, Gemini, Generic)",
        category=ResourceCategory.AI_GATEWAY,
    ),
    "aimodel": K8sResourceType(
        api_group=ApiGroups.F5_INFERENCE,
        api_version="v1alpha1",
        kind="AIModel",
        plural="aimodels",
        namespaced=True,
        display_name="F5 AI Model",
        description="Logical LLM model catalog entry with weighted multi-provider deployments and token pricing",
        category=ResourceCategory.AI_GATEWAY,
    ),
    "aigatewayprofile": K8sResourceType(
        api_group=ApiGroups.F5_INFERENCE,
        api_version="v1alpha1",
        kind="AIGatewayProfile",
        plural="aigatewayprofiles",
        namespaced=True,
        display_name="F5 AI Gateway Profile",
        description="Gateway policy profile for virtual keys, JWT auth, failover, prompt cache, and semantic model routing",
        category=ResourceCategory.AI_GATEWAY,
    ),
    "aigateway": K8sResourceType(
        api_group=ApiGroups.F5_K8S,
        api_version="v1",
        kind="AIGateway",
        plural="aigateways",
        namespaced=True,
        display_name="F5 AI Gateway Runtime",
        description="AI Gateway runtime readiness and data-plane status resource",
        category=ResourceCategory.AI_GATEWAY,
    ),
    "f5biganalyzer": K8sResourceType(
        api_group=ApiGroups.F5_NET,
        api_version="v1alpha1",
        kind="F5BigAnalyzer",
        plural="f5-big-analyzers",
        namespaced=True,
        display_name="F5 AI Analyzer",
        description="AI-powered load balancing analyzer for LLM inference workloads",
        category=ResourceCategory.AI_GATEWAY,
    ),
    "f5aianalyzer": K8sResourceType(
        api_group=ApiGroups.F5_NET,
        api_version="v1alpha1",
        kind="F5BigAnalyzer",
        plural="f5-big-analyzers",
        namespaced=True,
        display_name="F5 AI Analyzer",
        description="AI-powered load balancing analyzer for LLM inference workloads",
        category=ResourceCategory.AI_GATEWAY,
    ),
    "analyzer": K8sResourceType(
        api_group=ApiGroups.F5_K8S,
        api_version="v1",
        kind="Analyzer",
        plural="analyzers",
        namespaced=True,
        display_name="F5 Analyzer Engine",
        description="FLO-managed AI inference analyzer runtime",
        category=ResourceCategory.AI_GATEWAY,
    ),
    "f5epp": K8sResourceType(
        api_group=ApiGroups.F5_INFERENCE,
        api_version="v1alpha1",
        kind="F5EPP",
        plural="f5-epps",
        namespaced=True,
        display_name="F5 Endpoint Picker",
        description="AI inference routing analyzer server with KV-cache awareness, prompt prefix affinity, and prefill-decode disaggregation",
        category=ResourceCategory.AI_GATEWAY,
    ),
    "observer": K8sResourceType(
        api_group=ApiGroups.F5_K8S,
        api_version="v1",
        kind="Observer",
        plural="observers",
        namespaced=True,
        display_name="F5 Observer Telemetry",
        description="Multi-tenant performance monitoring and Prometheus metric extraction",
        category=ResourceCategory.F5_BNK,
    ),
    "scrapetemplate": K8sResourceType(
        api_group=ApiGroups.F5_METRICS,
        api_version="v1alpha1",
        kind="ScrapeTemplate",
        plural="scrapetemplates",
        namespaced=True,
        display_name="F5 Scrape Template",
        description="Observer metric scrape template (metrics.f5.com)",
        category=ResourceCategory.F5_BNK,
    ),
    "scrapeclass": K8sResourceType(
        api_group=ApiGroups.F5_METRICS,
        api_version="v1alpha1",
        kind="ScrapeClass",
        plural="scrapeclasses",
        namespaced=False,
        display_name="F5 Scrape Class",
        description="Observer cluster-wide metric scrape class (metrics.f5.com)",
        category=ResourceCategory.F5_BNK,
    ),
    "scrape": K8sResourceType(
        api_group=ApiGroups.F5_METRICS,
        api_version="v1alpha1",
        kind="Scrape",
        plural="scrapes",
        namespaced=True,
        display_name="F5 Metric Scrape",
        description="Observer metric scrape target definition (metrics.f5.com)",
        category=ResourceCategory.F5_BNK,
    ),
    # --- IPAM (fic.f5.com) ---
    "ipam": K8sResourceType(
        api_group=ApiGroups.F5_IPAM,
        api_version="v1",
        kind="IPAM",
        plural="ipams",
        namespaced=True,
        display_name="F5 IPAM",
        description="F5 IPAM Controller IP allocation resource",
        category=ResourceCategory.F5_BNK,
    ),
    "ipamrange": K8sResourceType(
        api_group=ApiGroups.F5_IPAM,
        api_version="v1",
        kind="IPAMRange",
        plural="ipamranges",
        namespaced=True,
        display_name="IPAM Range",
        description="F5 IPAM Controller IP address range allocation",
        category=ResourceCategory.F5_BNK,
    ),
    # =========================================================================
    # NVIDIA DPF RESOURCES — Provisioning (provisioning.dpu.nvidia.com)
    # DPU hardware lifecycle: discovery, inventory, BFB images, provisioning.
    # =========================================================================
    "dpudevice": K8sResourceType(
        api_group=ApiGroups.DPF_PROVISIONING,
        api_version="v1alpha1",
        kind="DPUDevice",
        plural="dpudevices",
        namespaced=True,
        display_name="DPU Device",
        description="Physical DPU inventory (serial, BMC IP, PCI addr, conditions)",
        category=ResourceCategory.DPF,
    ),
    "dpuset": K8sResourceType(
        api_group=ApiGroups.DPF_PROVISIONING,
        api_version="v1alpha1",
        kind="DPUSet",
        plural="dpusets",
        namespaced=True,
        display_name="DPU Set",
        description="Desired state for a group of DPUs (BFB image, flavor, rolling update)",
        category=ResourceCategory.DPF,
    ),
    "dpucluster": K8sResourceType(
        api_group=ApiGroups.DPF_PROVISIONING,
        api_version="v1alpha1",
        kind="DPUCluster",
        plural="dpuclusters",
        namespaced=True,
        display_name="DPU Cluster",
        description="DPU cluster control plane (Kamaji or static kubeconfig)",
        category=ResourceCategory.DPF,
    ),
    "dpu": K8sResourceType(
        api_group=ApiGroups.DPF_PROVISIONING,
        api_version="v1alpha1",
        kind="DPU",
        plural="dpus",
        namespaced=True,
        display_name="DPU",
        description="Individual DPU lifecycle (created by DPUSet controller)",
        category=ResourceCategory.DPF,
    ),
    "bfb": K8sResourceType(
        api_group=ApiGroups.DPF_PROVISIONING,
        api_version="v1alpha1",
        kind="BFB",
        plural="bfbs",
        namespaced=True,
        display_name="BFB Image",
        description="BlueField Boot image (downloaded from URL, flashed to DPUs)",
        category=ResourceCategory.DPF,
    ),
    "dpuflavor": K8sResourceType(
        api_group=ApiGroups.DPF_PROVISIONING,
        api_version="v1alpha1",
        kind="DPUFlavor",
        plural="dpuflavors",
        namespaced=True,
        display_name="DPU Flavor",
        description="Config template for DPU system-level settings",
        category=ResourceCategory.DPF,
    ),
    "dpunode": K8sResourceType(
        api_group=ApiGroups.DPF_PROVISIONING,
        api_version="v1alpha1",
        kind="DPUNode",
        plural="dpunodes",
        namespaced=True,
        display_name="DPU Node",
        description="Node-level grouping of DPUDevices",
        category=ResourceCategory.DPF,
    ),
    "dpudiscovery": K8sResourceType(
        api_group=ApiGroups.DPF_PROVISIONING,
        api_version="v1alpha1",
        kind="DPUDiscovery",
        plural="dpudiscoveries",
        namespaced=True,
        display_name="DPU Discovery",
        description="Auto-discover DPUs by scanning BMC IP ranges (zero-trust mode)",
        category=ResourceCategory.DPF,
    ),
    "dpunodemaintenance": K8sResourceType(
        api_group=ApiGroups.DPF_PROVISIONING,
        api_version="v1alpha1",
        kind="DPUNodeMaintenance",
        plural="dpunodemaintenances",
        namespaced=True,
        display_name="DPU Node Maintenance",
        description="Node drain coordination for DPU maintenance operations",
        category=ResourceCategory.DPF,
    ),
    # =========================================================================
    # NVIDIA DPF RESOURCES — Services (svc.dpu.nvidia.com)
    # DPU service lifecycle: Helm charts, service chains, interfaces.
    # =========================================================================
    "dpuservice": K8sResourceType(
        api_group=ApiGroups.DPF_SERVICE,
        api_version="v1alpha1",
        kind="DPUService",
        plural="dpuservices",
        namespaced=True,
        display_name="DPU Service",
        description="Deploy a Helm chart to DPU nodes (via ArgoCD)",
        category=ResourceCategory.DPF,
    ),
    "dpudeployment": K8sResourceType(
        api_group=ApiGroups.DPF_SERVICE,
        api_version="v1alpha1",
        kind="DPUDeployment",
        plural="dpudeployments",
        namespaced=True,
        display_name="DPU Deployment",
        description="Group of DPUServices + DPUSets for coordinated deployment",
        category=ResourceCategory.DPF,
    ),
    "dpuservicechain": K8sResourceType(
        api_group=ApiGroups.DPF_SERVICE,
        api_version="v1alpha1",
        kind="DPUServiceChain",
        plural="dpuservicechains",
        namespaced=True,
        display_name="DPU Service Chain",
        description="OVS flows for traffic steering between service functions",
        category=ResourceCategory.DPF,
    ),
    "dpuserviceinterface": K8sResourceType(
        api_group=ApiGroups.DPF_SERVICE,
        api_version="v1alpha1",
        kind="DPUServiceInterface",
        plural="dpuserviceinterfaces",
        namespaced=True,
        display_name="DPU Service Interface",
        description="OVS ports for service function chains",
        category=ResourceCategory.DPF,
    ),
    "dpuserviceipam": K8sResourceType(
        api_group=ApiGroups.DPF_SERVICE,
        api_version="v1alpha1",
        kind="DPUServiceIPAM",
        plural="dpuserviceipams",
        namespaced=True,
        display_name="DPU Service IPAM",
        description="IP address management for DPU service chains",
        category=ResourceCategory.DPF,
    ),
    "dpuservicecredreq": K8sResourceType(
        api_group=ApiGroups.DPF_SERVICE,
        api_version="v1alpha1",
        kind="DPUServiceCredentialRequest",
        plural="dpuservicecredentialrequests",
        namespaced=True,
        display_name="DPU Service Credential",
        description="Cross-cluster auth (host ↔ DPU cluster)",
        category=ResourceCategory.DPF,
    ),
    "servicechain": K8sResourceType(
        api_group=ApiGroups.DPF_SERVICE,
        api_version="v1alpha1",
        kind="ServiceChain",
        plural="servicechains",
        namespaced=True,
        display_name="Service Chain",
        description="Service chain definition for DPU traffic steering",
        category=ResourceCategory.DPF,
    ),
    "serviceinterface": K8sResourceType(
        api_group=ApiGroups.DPF_SERVICE,
        api_version="v1alpha1",
        kind="ServiceInterface",
        plural="serviceinterfaces",
        namespaced=True,
        display_name="Service Interface",
        description="Service interface for DPU service function chains",
        category=ResourceCategory.DPF,
    ),
    # =========================================================================
    # NVIDIA DPF RESOURCES — Operator (operator.dpu.nvidia.com)
    # =========================================================================
    "dpfoperatorconfig": K8sResourceType(
        api_group=ApiGroups.DPF_OPERATOR,
        api_version="v1alpha1",
        kind="DPFOperatorConfig",
        plural="dpfoperatorconfigs",
        namespaced=True,
        display_name="DPF Operator Config",
        description="Global DPF operator configuration (system components, networking)",
        category=ResourceCategory.DPF,
    ),
    # =========================================================================
    # F5 CIS RESOURCES (cis.f5.com) — D-023 Phase 1
    # Display overlay only (D-019): unknown CIS kinds still surface as
    # "discovered" — these entries just add friendly names and a category.
    # =========================================================================
    "cis_virtualserver": K8sResourceType(
        api_group=ApiGroups.F5_CIS,
        api_version="v1",
        kind="VirtualServer",
        plural="virtualservers",
        namespaced=True,
        display_name="CIS Virtual Server",
        description="F5 CIS VirtualServer — L7 virtual server for BIG-IP (EOL Apr 2026)",
        category=ResourceCategory.F5_CIS,
    ),
    "cis_transportserver": K8sResourceType(
        api_group=ApiGroups.F5_CIS,
        api_version="v1",
        kind="TransportServer",
        plural="transportservers",
        namespaced=True,
        display_name="CIS Transport Server",
        description="F5 CIS TransportServer — L4 TCP/UDP virtual server for BIG-IP (EOL Apr 2026)",
        category=ResourceCategory.F5_CIS,
    ),
    "cis_ingresslink": K8sResourceType(
        api_group=ApiGroups.F5_CIS,
        api_version="v1",
        kind="IngressLink",
        plural="ingresslinks",
        namespaced=True,
        display_name="CIS IngressLink",
        description="F5 CIS IngressLink — NGINX Ingress + BIG-IP integration (EOL Apr 2026)",
        category=ResourceCategory.F5_CIS,
    ),
    "cis_tlsprofile": K8sResourceType(
        api_group=ApiGroups.F5_CIS,
        api_version="v1",
        kind="TLSProfile",
        plural="tlsprofiles",
        namespaced=True,
        display_name="CIS TLS Profile",
        description="F5 CIS TLSProfile — TLS termination configuration for BIG-IP (EOL Apr 2026)",
        category=ResourceCategory.F5_CIS,
    ),
    "cis_policy": K8sResourceType(
        api_group=ApiGroups.F5_CIS,
        api_version="v1",
        kind="Policy",
        plural="policies",
        namespaced=True,
        display_name="CIS Policy",
        description="F5 CIS Policy — reusable traffic policy for VirtualServer/TransportServer (EOL Apr 2026)",
        category=ResourceCategory.F5_CIS,
    ),
    # =========================================================================
    # F5 CNF (Cloud-Native Network Functions) RESOURCES (k8s.f5net.com)
    # =========================================================================
    "f5bigdns": K8sResourceType(
        api_group=ApiGroups.F5_NET,
        api_version="v1",
        kind="F5BigDnsApp",
        plural="f5-big-dns-apps",
        namespaced=True,
        display_name="F5 CNF DNS App",
        description="F5 Cloud-Native Network Function high-performance DNS server and cache profile",
        category=ResourceCategory.F5_CNF,
    ),
    "f5bigdnsapp": K8sResourceType(
        api_group=ApiGroups.F5_NET,
        api_version="v1",
        kind="F5BigDnsApp",
        plural="f5-big-dns-apps",
        namespaced=True,
        display_name="F5 CNF DNS App",
        description="F5 Cloud-Native Network Function high-performance DNS server and cache profile",
        category=ResourceCategory.F5_CNF,
    ),
    "f5bigdnszone": K8sResourceType(
        api_group=ApiGroups.F5_NET,
        api_version="v1",
        kind="F5BigDnsZone",
        plural="f5-big-dns-zones",
        namespaced=True,
        display_name="F5 CNF DNS Zone",
        description="Authoritative DNS zone managed by F5 CNF DNS",
        category=ResourceCategory.F5_CNF,
    ),
    "f5bigdnslocalzone": K8sResourceType(
        api_group=ApiGroups.F5_NET,
        api_version="v1",
        kind="F5BigDnsLocalZone",
        plural="f5-big-dns-local-zones",
        namespaced=True,
        display_name="F5 CNF DNS Local Zone",
        description="Local RPZ / override DNS zone managed by F5 CNF DNS",
        category=ResourceCategory.F5_CNF,
    ),
    "f5bigcgnat": K8sResourceType(
        api_group=ApiGroups.F5_NET,
        api_version="v1",
        kind="F5BigNatPolicy",
        plural="f5-big-nat-policies",
        namespaced=True,
        display_name="F5 Carrier-Grade NAT",
        description="F5 CNF Large-Scale NAT44 / CGNAT policy",
        category=ResourceCategory.F5_CNF,
    ),
    "f5bignatpolicy": K8sResourceType(
        api_group=ApiGroups.F5_NET,
        api_version="v1",
        kind="F5BigNatPolicy",
        plural="f5-big-nat-policies",
        namespaced=True,
        display_name="F5 NAT Policy",
        description="F5 CNF Large-Scale NAT44 / CGNAT policy",
        category=ResourceCategory.F5_CNF,
    ),
    "f5bigdiameter": K8sResourceType(
        api_group=ApiGroups.F5_NET,
        api_version="v1",
        kind="F5BigDiameterEndpoint",
        plural="f5-big-diameter-endpoints",
        namespaced=True,
        display_name="F5 Diameter Endpoint",
        description="F5 CNF 4G/5G Diameter signaling endpoint and routing profile",
        category=ResourceCategory.F5_CNF,
    ),
    "f5bigdiameterendpoint": K8sResourceType(
        api_group=ApiGroups.F5_NET,
        api_version="v1",
        kind="F5BigDiameterEndpoint",
        plural="f5-big-diameter-endpoints",
        namespaced=True,
        display_name="F5 Diameter Endpoint",
        description="F5 CNF 4G/5G Diameter signaling endpoint and routing profile",
        category=ResourceCategory.F5_CNF,
    ),
    "f5spkingressngap": K8sResourceType(
        api_group=ApiGroups.F5_NET,
        api_version="v1",
        kind="F5SPKIngressNGAP",
        plural="f5-spk-ingressngaps",
        namespaced=True,
        display_name="F5 5G NGAP Ingress",
        description="F5 CNF 5G Next Generation Application Protocol (NGAP/SCTP) ingress",
        category=ResourceCategory.F5_CNF,
    ),
    "f5bigipspolicy": K8sResourceType(
        api_group=ApiGroups.F5_NET,
        api_version="v1",
        kind="F5BigIpsPolicy",
        plural="f5-big-ips-policies",
        namespaced=True,
        display_name="F5 IPS Policy",
        description="F5 CNF Intrusion Prevention System (IPS) signature policy",
        category=ResourceCategory.F5_CNF,
    ),
    "f5bigipipolicy": K8sResourceType(
        api_group=ApiGroups.F5_NET,
        api_version="v1",
        kind="F5BigIpiPolicy",
        plural="f5-big-ipi-policies",
        namespaced=True,
        display_name="F5 IP Intelligence Policy",
        description="F5 CNF IP Intelligence (IPI) reputation enforcement policy",
        category=ResourceCategory.F5_CNF,
    ),
    "f5bigpepolicy": K8sResourceType(
        api_group=ApiGroups.F5_NET,
        api_version="v1",
        kind="F5BigPePolicy",
        plural="f5-big-pe-policies",
        namespaced=True,
        display_name="F5 Policy Enforcement",
        description="F5 CNF subscriber Policy Enforcement Manager (PEM) policy",
        category=ResourceCategory.F5_CNF,
    ),
    "f5bigdpiprofile": K8sResourceType(
        api_group=ApiGroups.F5_NET,
        api_version="v1",
        kind="F5BigDpiProfile",
        plural="f5-big-dpi-profiles",
        namespaced=True,
        display_name="F5 DPI Profile",
        description="F5 CNF Deep Packet Inspection (DPI) classification profile",
        category=ResourceCategory.F5_CNF,
    ),
    "f5bigikepeer": K8sResourceType(
        api_group=ApiGroups.F5_NET,
        api_version="v1",
        kind="F5BigIkePeer",
        plural="f5-big-ike-peers",
        namespaced=True,
        display_name="F5 IPsec IKE Peer",
        description="F5 CNF IPsec IKEv2 tunnel peer configuration",
        category=ResourceCategory.F5_CNF,
    ),
    "f5bigcontextsecure": K8sResourceType(
        api_group=ApiGroups.F5_NET,
        api_version="v1",
        kind="F5BigContextSecure",
        plural="f5-big-context-secures",
        namespaced=True,
        display_name="F5 Secure Context",
        description="F5 CNF tenant firewall and security context binding",
        category=ResourceCategory.F5_CNF,
    ),
    "f5bigddosprofile": K8sResourceType(
        api_group=ApiGroups.F5_NET,
        api_version="v1",
        kind="F5BigDdosProfile",
        plural="f5-big-ddos-profiles",
        namespaced=True,
        display_name="F5 DDoS Profile",
        description="F5 CNF per-context DDoS mitigation profile",
        category=ResourceCategory.F5_CNF,
    ),
    "f5bigipam": K8sResourceType(
        api_group=ApiGroups.F5_NET,
        api_version="v1",
        kind="F5BigIpam",
        plural="f5bigipams",
        namespaced=True,
        display_name="F5 CNF IPAM",
        description="F5 CNF IP address management pool for secondary interfaces",
        category=ResourceCategory.F5_CNF,
    ),
    "f5bignatpool": K8sResourceType(
        api_group=ApiGroups.F5_NET,
        api_version="v1",
        kind="F5BigNatPool",
        plural="f5bignatpools",
        namespaced=True,
        display_name="F5 NAT Pool",
        description="F5 CNF Public IP NAT translation pool",
        category=ResourceCategory.F5_CNF,
    ),
    "f5bigdnscache": K8sResourceType(
        api_group=ApiGroups.F5_NET,
        api_version="v1",
        kind="F5BigDnsCache",
        plural="f5-big-dns-caches",
        namespaced=True,
        display_name="F5 DNS Cache Resolver",
        description="TMM DNS cache and resolver (required as aigw-dns-resolver for AI Gateway upstream resolution)",
        category=ResourceCategory.F5_CNF,
    ),
    "f5biggslbinstance": K8sResourceType(
        api_group=ApiGroups.F5_NET,
        api_version="v1",
        kind="F5BigGslbInstance",
        plural="f5-big-gslb-instances",
        namespaced=True,
        display_name="F5 GSLB Instance",
        description="Global Server Load Balancing (GSLB) engine instance",
        category=ResourceCategory.F5_CNF,
    ),
    "f5biggslbzone": K8sResourceType(
        api_group=ApiGroups.F5_NET,
        api_version="v1",
        kind="F5BigGslbZone",
        plural="f5-big-gslb-zones",
        namespaced=True,
        display_name="F5 GSLB Zone",
        description="Global Server Load Balancing DNS zone configuration",
        category=ResourceCategory.F5_CNF,
    ),
    "f5biggslbpool": K8sResourceType(
        api_group=ApiGroups.F5_NET,
        api_version="v1",
        kind="F5BigGslbPool",
        plural="f5-big-gslb-pools",
        namespaced=True,
        display_name="F5 GSLB Pool",
        description="Global Server Load Balancing multi-site endpoint pool",
        category=ResourceCategory.F5_CNF,
    ),
    "f5biggslbwideip": K8sResourceType(
        api_group=ApiGroups.F5_NET,
        api_version="v1",
        kind="F5BigGslbWideip",
        plural="f5-big-gslb-wideips",
        namespaced=True,
        display_name="F5 GSLB WideIP",
        description="Global Server Load Balancing WideIP domain routing rule",
        category=ResourceCategory.F5_CNF,
    ),
}


# =============================================================================
# HELPER FUNCTIONS
# =============================================================================


def get_resource_type(key: str) -> K8sResourceType:
    """Get a resource type by key."""
    resource_type = RESOURCE_REGISTRY.get(key)
    if not resource_type:
        raise ValueError(f"Unknown resource type: {key}")
    return resource_type


def list_resource_types() -> dict[str, K8sResourceType]:
    """Get all registered resource types."""
    return RESOURCE_REGISTRY.copy()


def list_namespaced_resources() -> dict[str, K8sResourceType]:
    """Get all namespaced resource types."""
    return {k: v for k, v in RESOURCE_REGISTRY.items() if v.namespaced}


def list_cluster_resources() -> dict[str, K8sResourceType]:
    """Get all cluster-scoped (non-namespaced) resource types."""
    return {k: v for k, v in RESOURCE_REGISTRY.items() if not v.namespaced}


def list_resources_by_category(category: str) -> dict[str, K8sResourceType]:
    """Get all resource types for a specific category."""
    return {k: v for k, v in RESOURCE_REGISTRY.items() if v.category == category}


def list_categories() -> list:
    """Get all unique categories."""
    return list(set(v.category for v in RESOURCE_REGISTRY.values()))
