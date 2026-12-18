/**
 * F5 BNK (BIG-IP Next for Kubernetes) Page
 *
 * Thin orchestrator that wires together:
 * - f5bnk-parts/F5BNKSidebar — category navigation
 * - f5bnk-parts/F5BNKResourceTable — table + registry-driven action menus
 * - f5bnk-parts/F5BNKDetailPanel — detail panel with registry-driven component lookup
 * - f5bnk-parts/resource-registry — maps resource.kind → components/actions/icons
 */

import {
  lazy,
  Suspense,
  useState,
  useEffect,
  useRef,
  useCallback,
  useMemo,
} from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { cn } from "@/lib/utils";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { TableCell, TableHead } from "@/components/ui/table";
import { ClusterScopePickerCard } from "@/components/k8s/ClusterScopePickerCard";
import { ResourcePageHeader } from "@/components/layout/ResourcePageHeader";
import { ResourceExplorerLayout } from "@/components/layout/ResourceExplorerLayout";
import { ResourceSidebarViewTabs } from "@/components/layout/ResourceCategorySidebar";
import { CollapsibleInnerSidebar } from "@/components/layout/InnerSidebar";
import { ResourceViewTabs } from "@/components/layout/ResourceViewTabs";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import {
  AlertTriangle,
  Activity,
  Plus,
  Globe,
  Shield,
  ShieldAlert,
  ChevronDown,
  List,
  FileText,
  Code,
  Download,
  Network,
} from "lucide-react";
import { useQuery, useQueryClient, useIsFetching } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { useProjectClusters, useClusterNamespaces } from "@/hooks/useK8s";
import { refreshBnkData, useBnkData } from "@/hooks/k8s/useBnk";
import { refreshLicensing } from "@/hooks/useLicensing";
import { keepPreviousForScope } from "@/lib/queryKeys";
import { useAllClusters } from "@/hooks/useK8sClusters";
import { useBnkConsumption } from "@/hooks/useSystem";
import { useProjects } from "@/hooks/useProjects";
import { parseApiError } from "@/lib/error-handler";
import { Skeleton } from "@/components/ui/skeleton";
import { SkeletonTable } from "@/components/ui/skeleton-table";
import { EmptyState } from "@/components/ui/empty-state";
import { useDebounce } from "@/hooks/useDebounce";
import { useAutoSelectProjectCluster } from "@/hooks/useAutoSelectProjectCluster";
import { useLinkedClusterProject } from "@/hooks/useLinkedClusterProject";
import { useKeyboardShortcuts } from "@/hooks/useKeyboardShortcuts";
import { BNKHealthDashboard } from "@/components/k8s/BNKHealthDashboard";
import type { TopologyResourceSelection } from "@/components/k8s/F5BNKTopologyViewer";

const ResourceDescribeViewer = lazy(() =>
  import("@/components/k8s/ResourceDescribeViewer").then((m) => ({
    default: m.ResourceDescribeViewer,
  })),
);
const ResourceDeleteDialog = lazy(() =>
  import("@/components/k8s/ResourceDeleteDialog").then((m) => ({
    default: m.ResourceDeleteDialog,
  })),
);
const ResourceEditDialog = lazy(() =>
  import("@/components/k8s/ResourceEditDialog").then((m) => ({
    default: m.ResourceEditDialog,
  })),
);
const ResourceCreateDialog = lazy(() =>
  import("@/components/k8s/ResourceCreateDialog").then((m) => ({
    default: m.ResourceCreateDialog,
  })),
);
const F5iRuleViewer = lazy(() =>
  import("@/components/k8s/F5iRuleViewer").then((m) => ({
    default: m.F5iRuleViewer,
  })),
);
const BackendsCollection = lazy(() =>
  import("@/components/k8s/BackendsCollection").then((m) => ({
    default: m.BackendsCollection,
  })),
);
const PolicyBuilder = lazy(() =>
  import("@/components/k8s/PolicyBuilder").then((m) => ({
    default: m.PolicyBuilder,
  })),
);
const ConfigBuilder = lazy(() =>
  import("@/components/k8s/ConfigBuilder").then((m) => ({
    default: m.ConfigBuilder,
  })),
);
const BNKUpgradePanel = lazy(() =>
  import("@/components/k8s/BNKUpgradePanel").then((m) => ({
    default: m.BNKUpgradePanel,
  })),
);
const BNKReleaseRegistry = lazy(() =>
  import("@/components/k8s/BNKReleaseRegistry").then((m) => ({
    default: m.BNKReleaseRegistry,
  })),
);
const TrafficFlowOverview = lazy(() =>
  import("@/components/k8s/TrafficFlowOverview").then((m) => ({
    default: m.TrafficFlowOverview,
  })),
);
const F5BNKTopologyViewer = lazy(() =>
  import("@/components/k8s/F5BNKTopologyViewer").then((m) => ({
    default: m.F5BNKTopologyViewer,
  })),
);
const F5BNKCanvasView = lazy(() =>
  import("@/components/k8s/bnk-canvas/F5BNKCanvasView").then((m) => ({
    default: m.F5BNKCanvasView,
  })),
);
const F5BNKPolicyViewer = lazy(() =>
  import("@/components/k8s/F5BNKPolicyViewer").then((m) => ({
    default: m.F5BNKPolicyViewer,
  })),
);
const RunbookWizard = lazy(() =>
  import("@/components/runbooks/RunbookWizard").then((m) => ({
    default: m.RunbookWizard,
  })),
);
const QKViewPanel = lazy(() =>
  import("@/components/k8s/QKViewPanel").then((m) => ({
    default: m.QKViewPanel,
  })),
);
const LicensingPanel = lazy(() =>
  import("@/components/k8s/LicensingPanel").then((m) => ({
    default: m.LicensingPanel,
  })),
);
const TMMDebugPanel = lazy(() =>
  import("@/components/k8s/TMMDebugPanel").then((m) => ({
    default: m.TMMDebugPanel,
  })),
);
const RecoveryPanel = lazy(() =>
  import("@/components/k8s/RecoveryPanel").then((m) => ({
    default: m.RecoveryPanel,
  })),
);
// DPFInfrastructurePanel moved to Fleet page (/fleet?tab=dpf)
import { DEBOUNCE_MS } from "@/lib/constants";
import { notify } from "@/lib/notify";
import { STORAGE_KEYS } from "@/lib/storage-keys";
import { ConnectivityGate } from "@/components/ConnectivityGate";
import { useClusterReachable, useConnectivity } from "@/hooks/useConnectivity";
import { reachabilityKey } from "@/lib/api/connectivity";
import type { K8sResource, K8sCluster } from "@/types/kubernetes";

const EMPTY_CLUSTERS: K8sCluster[] = [];

import {
  VIEW_HEALTH,
  VIEW_POLICY_MAP,
  VIEW_AI_ANALYZERS,
  VIEW_TOPOLOGY,
  VIEW_CANVAS,
  VIEW_TRAFFIC_FLOW,
  VIEW_UPGRADE,
  VIEW_DIAGNOSTICS,
  VIEW_BACKENDS,
  VIEW_POLICY_BUILDER,
  VIEW_CONFIG_BUILDER,
  VIEW_DPF_INFRA,
  VIEW_A2A_DISCOVERY,
  VIEW_A2A_TEMPLATES,
  VIEW_A2A_IRULE_LIBRARY,
  VIEW_A2A_REFERENCE,
  isSpecialView,
  F5BNKSidebar,
  F5BNKResourceTable,
  F5BNKDetailPanel,
  getResourceTypeKey,
} from "./f5bnk-parts";
import { useCrds } from "@/hooks/useCrds";
import { useRole } from "@/hooks/useRole";
import { useAuthStore } from "@/stores/authStore";
import {
  buildBnkCategories,
  BNK_CRD_GROUPS,
  isBnk24Cluster,
} from "./f5bnk-parts/bnk-categories";

// ---------------------------------------------------------------------------
// Diagnostics View — tabbed layout: Licensing + TMM Debug + QKView + Runbooks + Recovery
// ---------------------------------------------------------------------------

const DIAGNOSTIC_TABS = new Set([
  "licensing",
  "tmm-debug",
  "qkview",
  "runbooks",
  "recovery",
]);

type DiagnosticTab =
  | "licensing"
  | "tmm-debug"
  | "qkview"
  | "runbooks"
  | "recovery";

function DiagnosticsView({
  clusterId,
  descClass,
}: {
  clusterId: number;
  descClass: string;
}) {
  const [searchParams, setSearchParams] = useSearchParams();
  const urlTab = (searchParams.get("tab") || "").toLowerCase().trim();
  const [activeTab, setActiveTab] = useState<DiagnosticTab>(() =>
    DIAGNOSTIC_TABS.has(urlTab) ? (urlTab as DiagnosticTab) : "licensing",
  );

  useEffect(() => {
    if (DIAGNOSTIC_TABS.has(urlTab) && urlTab !== activeTab) {
      setActiveTab(urlTab as DiagnosticTab);
    }
  }, [urlTab, activeTab]);

  return (
    <div className="p-6 overflow-y-auto">
      <div className="w-full">
        <div className="mb-6">
          <h2 className="text-xl font-semibold mb-2">Diagnostics</h2>
          <p className={descClass}>
            License diagnostics, TMM inspection, QKView collection, runbooks,
            and recovery actions for BNK
          </p>
          <p className="text-xs mt-2 text-muted-foreground">
            Next step: validate proxy behavior in{" "}
            <Link
              to={clusterId ? `/benchmarks?cluster=${clusterId}` : "/benchmarks"}
              className="font-medium underline-offset-2 hover:underline text-primary"
            >
              Performance Benchmarks
            </Link>
            .
          </p>
        </div>

        {/* Tab Buttons */}
        <div className="mb-6">
          <ResourceViewTabs
            variant="inline"
            aria-label="Diagnostics views"
            active={activeTab}
            onChange={(tab) => {
              const nextTab = tab as DiagnosticTab;
              setActiveTab(nextTab);
              const next = new URLSearchParams(searchParams);
              next.set("tab", nextTab);
              setSearchParams(next, { replace: true });
            }}
            tabs={[
              { key: "licensing", label: "Licensing" },
              { key: "tmm-debug", label: "TMM Debug" },
              { key: "qkview", label: "QKView" },
              { key: "runbooks", label: "Runbooks" },
              { key: "recovery", label: "Recovery" },
            ]}
          />
        </div>

        {/* Tab Content */}
        <Suspense fallback={<Skeleton className="h-64 w-full" />}>
          {activeTab === "licensing" && <LicensingPanel clusterId={clusterId} />}
          {activeTab === "tmm-debug" && <TMMDebugPanel clusterId={clusterId} />}
          {activeTab === "qkview" && <QKViewPanel clusterId={clusterId} />}
          {activeTab === "runbooks" && <RunbookWizard clusterId={clusterId} />}
          {activeTab === "recovery" && <RecoveryPanel clusterId={clusterId} />}
        </Suspense>
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Special View Renderers
// ---------------------------------------------------------------------------

interface SpecialViewProps {
  clusterId: number;
  namespace: string | undefined;
  searchQuery?: string;
  selectedResourceName?: string;
  apiGeneration?: "2.3" | "2.4";
  canWrite?: boolean;
  onTopologySelect?: (selection: TopologyResourceSelection) => void;
  onNavigateView?: (viewKey: string) => void;
  onRedirectToFleetDpf?: (clusterId: number) => void;
}

function isA2AView(viewType: string): boolean {
  return (
    viewType === VIEW_A2A_DISCOVERY ||
    viewType === VIEW_A2A_TEMPLATES ||
    viewType === VIEW_A2A_IRULE_LIBRARY ||
    viewType === VIEW_A2A_REFERENCE
  );
}

function renderSpecialView(
  viewType: string,
  {
    clusterId,
    namespace,
    searchQuery,
    apiGeneration,
    canWrite,
    onTopologySelect,
    onNavigateView,
    onRedirectToFleetDpf,
  }: SpecialViewProps,
) {
  const descClass = "text-sm text-muted-foreground";

  switch (viewType) {
    case VIEW_TRAFFIC_FLOW:
      return (
        <div className="p-6 overflow-y-auto">
          <div className="mb-6">
            <h2 className="text-xl font-semibold mb-2">
              Traffic Flow Pipeline
            </h2>
            <p className={descClass}>
              End-to-end data plane pipeline from client ingress through Gateway
              listeners to backend workloads
            </p>
          </div>
          <TrafficFlowOverview
            clusterId={clusterId}
            namespace={namespace}
            searchQuery={searchQuery}
            onSelectResource={onTopologySelect}
            onNavigateView={onNavigateView}
          />
        </div>
      );

    case VIEW_TOPOLOGY:
      return (
        <div className="p-6 overflow-y-auto">
          <div className="mb-6">
            <h2 className="text-xl font-semibold mb-2">
              Object Topology Graph
            </h2>
            <p className={descClass}>
              Declarative Kubernetes resource graph connecting Gateways, Routes,
              Security Extensions, and Analyzers
            </p>
          </div>
          <F5BNKTopologyViewer
            clusterId={clusterId}
            namespace={namespace}
            onSelectResource={onTopologySelect}
          />
        </div>
      );

    case VIEW_CANVAS:
      return (
        <div className="flex h-full min-h-0 flex-col p-6">
          <div className="mb-4">
            <h2 className="text-xl font-semibold mb-2">Topology Canvas</h2>
            <p className={descClass}>
              Every BIG-IP Next resource and how it connects: one row per
              Gateway family, grouped by GatewayClass, with broken references
              and attachment findings
            </p>
          </div>
          <div className="min-h-0 flex-1">
            <F5BNKCanvasView
              clusterId={clusterId}
              namespace={namespace}
              onSelectResource={onTopologySelect}
            />
          </div>
        </div>
      );

    case VIEW_POLICY_MAP:
      return (
        <div className="p-6 overflow-y-auto">
          <div className="mb-6">
            <h2 className="text-xl font-semibold mb-2">
              Policy & Security Matrix
            </h2>
            <p className={descClass}>
              Association mapping of BNK Security Policies, Firewall Rules, and
              DDoS profiles attached to listeners
            </p>
          </div>
          <F5BNKPolicyViewer
            clusterId={clusterId}
            namespace={namespace}
            onSelectResource={onTopologySelect}
          />
        </div>
      );

    case VIEW_HEALTH:
      return (
        <div className="p-6 overflow-y-auto">
          <div className="mb-6">
            <h2 className="text-xl font-semibold mb-2">F5 BNK Overview</h2>
            <p className={descClass}>
              Overview of F5 BIG-IP Next for Kubernetes platform components,
              data-plane readiness, gateways, and recommendations —
              auto-refreshes every 30 seconds
            </p>
          </div>
          <BNKHealthDashboard clusterId={clusterId} namespace={namespace} />
        </div>
      );

    case VIEW_UPGRADE:
      return (
        <div className="p-6 overflow-y-auto">
          <div className="w-full">
            <div className="mb-6">
              <h2 className="text-xl font-semibold mb-2">BNK Upgrade</h2>
              <p className={descClass}>
                Manage BNK platform upgrades with pre-flight checks, rolling
                execution, and rollback support
              </p>
            </div>
            <BNKUpgradePanel clusterId={clusterId} />
            <div className="mt-6">
              <BNKReleaseRegistry clusterId={clusterId} />
            </div>
          </div>
        </div>
      );

    case VIEW_BACKENDS:
      return (
        <div className="p-6 overflow-y-auto">
          <div className="mb-6">
            <h2 className="text-xl font-semibold mb-2">Backends</h2>
            <p className={descClass}>
              Services cross-referenced with route backends — see which are
              mapped vs available
            </p>
          </div>
          <BackendsCollection clusterId={clusterId} namespace={namespace} />
        </div>
      );

    case VIEW_POLICY_BUILDER:
      return (
        <div className="p-6 overflow-y-auto">
          <div className="mb-6">
            <h2 className="text-xl font-semibold mb-2">Policy Builder</h2>
            <p className={descClass}>
              Visually create and attach security, network, and application
              policies to Gateway listeners
            </p>
          </div>
          <PolicyBuilder
            clusterId={clusterId}
            namespace={namespace}
            apiGeneration={apiGeneration}
            canWrite={canWrite}
          />
        </div>
      );

    case VIEW_CONFIG_BUILDER:
      return (
        <div className="p-6 overflow-y-auto">
          <div className="mb-6">
            <h2 className="text-xl font-semibold mb-2">
              Configuration Builder
            </h2>
            <p className={descClass}>
              Multi-step wizard to create complete Gateway configurations —
              listeners, routes, security, and network policies
            </p>
          </div>
          <ConfigBuilder
            clusterId={clusterId}
            namespace={namespace}
            apiGeneration={apiGeneration}
            canWrite={canWrite}
          />
        </div>
      );

    case VIEW_DPF_INFRA:
      // DPF moved to Fleet page — redirect immediately
      onRedirectToFleetDpf?.(clusterId);
      return null;

    case VIEW_DIAGNOSTICS:
      return <DiagnosticsView clusterId={clusterId} descClass={descClass} />;

    default:
      return null;
  }
}

// ---------------------------------------------------------------------------
// Main Component
// ---------------------------------------------------------------------------

function mapParamToViewOrResource(
  param?: string | null,
  is24Plus?: boolean,
): string | null {
  if (!param) return null;
  const p = param.toLowerCase().trim();
  if (p === "topology" || p === "view-topology") return VIEW_TOPOLOGY;
  if (p === "canvas" || p === "view-canvas") return VIEW_CANVAS;
  if (
    p === "traffic-flow" ||
    p === "trafficflow" ||
    p === "view-traffic-flow" ||
    p === "pipeline"
  )
    return VIEW_TRAFFIC_FLOW;
  if (
    p === "health" ||
    p === "view-health" ||
    p === "dashboard" ||
    p === "health-dashboard"
  )
    return VIEW_HEALTH;
  if (
    p === "policy-map" ||
    p === "policymap" ||
    p === "view-policy-map" ||
    p === "matrix"
  )
    return VIEW_POLICY_MAP;
  if (
    p === "diagnostics" ||
    p === "view-diagnostics" ||
    DIAGNOSTIC_TABS.has(p)
  )
    return VIEW_DIAGNOSTICS;
  if (p === "upgrade" || p === "view-upgrade" || p === "releases")
    return VIEW_UPGRADE;
  if (p === "backends" || p === "view-backends") return VIEW_BACKENDS;
  if (
    p === "policy-builder" ||
    p === "policybuilder" ||
    p === "view-policy-builder"
  )
    return VIEW_POLICY_BUILDER;
  if (
    p === "config-builder" ||
    p === "configbuilder" ||
    p === "view-config-builder"
  )
    return VIEW_CONFIG_BUILDER;
  if (
    p === "a2a" ||
    p === "a2a-agents" ||
    p === "a2a-discovery" ||
    p === "view-a2a-discovery" ||
    p === "agent-discovery"
  )
    return VIEW_A2A_DISCOVERY;
  if (p === "a2a-templates" || p === "view-a2a-templates" || p === "templates")
    return VIEW_A2A_TEMPLATES;
  if (
    p === "a2a-irule-library" ||
    p === "view-a2a-irule-library" ||
    p === "a2a-irules"
  )
    return VIEW_A2A_IRULE_LIBRARY;
  if (
    p === "a2a-reference" ||
    p === "view-a2a-reference" ||
    p === "protocol-reference"
  )
    return VIEW_A2A_REFERENCE;
  if (p === "ai-analyzers" || p === "aianalyzers" || p === "view-ai-analyzers")
    return VIEW_AI_ANALYZERS;
  if (
    p === "ai-analyzer" ||
    p === "f5aianalyzer" ||
    p === "f5biganalyzer" ||
    p === "f5-big-analyzers"
  )
    return "f5aianalyzer";

  // CRD aliases
  if (
    p === "egress" ||
    p === "f5-spk-egress" ||
    p === "f5spkegress" ||
    p === "f5-spk-egresses"
  )
    return is24Plus ? "egressgateway" : "f5spkegress";
  if (p === "snatpool" || p === "f5spksnatpool" || p === "f5-spk-snatpools")
    return "f5spksnatpool";
  if (p === "gateway" || p === "gateways") return "gateway";
  if (p === "gatewayclass" || p === "gatewayclasses") return "gatewayclass";
  if (p === "httproute" || p === "httproutes") return "httproute";
  if (p === "grpcroute" || p === "grpcroutes") return "grpcroute";
  if (p === "tcproute" || p === "tcproutes") return "tcproute";
  if (p === "udproute" || p === "udproutes") return "udproute";
  if (p === "tlsroute" || p === "tlsroutes") return "tlsroute";
  if (p === "l4route" || p === "l4routes")
    return is24Plus ? "l4route_24" : "l4route";
  if (
    p === "bnkgateway" ||
    p === "f5bnkgateway" ||
    p === "f5-bnkgateways" ||
    p === "f5-bnkgateway"
  )
    return "f5bnkgateway";
  if (p === "securitypolicy") return is24Plus ? "secpolicy" : "bnksecpolicy";
  if (p === "bnksecpolicy") return "bnksecpolicy";
  if (p === "secpolicy" || p === "secpolicies") return "secpolicy";
  if (p === "networkpolicy") return is24Plus ? "netpolicy" : "bnknetpolicy";
  if (p === "bnknetpolicy") return "bnknetpolicy";
  if (p === "netpolicy" || p === "netpolicies") return "netpolicy";
  if (p === "apppolicy" || p === "apppolicies") return "apppolicy";
  if (p === "f5bigfwpolicy" || p === "firewallpolicy") return "f5bigfwpolicy";
  if (p === "f5bigfwrulelist" || p === "firewallrules")
    return "f5bigfwrulelist";
  if (p === "f5bigcneirule" || p === "irules" || p === "irule")
    return "f5bigcneirule";
  if (p === "globaloptions")
    return is24Plus ? "f5bigglobaloptions" : "f5spkglobaloptions";
  if (p === "pool" || p === "pools" || p === "f5pool") return "f5pool";
  if (
    p === "virtualserver" ||
    p === "f5virtualserver" ||
    p === "f5-virtualservers"
  )
    return "f5virtualserver";
  if (p === "f5spkvxlan") return "vxlan";
  if (p === "f5biggretunnel") return "gretunnel";

  return p;
}

export default function F5BNK() {
  const borderDefault = "border-border";
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const currentUser = useAuthStore((s) => s.user);
  const { isOperator } = useRole();
  const canWrite = !currentUser || isOperator;
  const redirectToFleetDpf = useCallback(
    (clusterId: number) => {
      navigate(`/infrastructure?tab=dpus&cluster=${clusterId}`, {
        replace: true,
      });
    },
    [navigate],
  );

  // Project and cluster selection (persisted to localStorage)
  const { data: projects } = useProjects();
  const { data: allClustersResponse } = useAllClusters();
  const allClusters = useMemo(
    () => allClustersResponse?.clusters ?? EMPTY_CLUSTERS,
    [allClustersResponse?.clusters],
  );

  const [selectedProject, setSelectedProject] = useState<number | null>(() => {
    const fromUrl = searchParams.get("project");
    if (fromUrl === "all") return null;
    if (fromUrl) {
      const parsed = parseInt(fromUrl);
      if (!Number.isNaN(parsed)) return parsed;
    }
    const stored = localStorage.getItem(STORAGE_KEYS.BNK_PROJECT);
    return stored ? parseInt(stored) : null;
  });
  const [selectedCluster, setSelectedCluster] = useState<number | null>(() => {
    const fromUrl = searchParams.get("cluster");
    if (fromUrl === "all") return null;
    if (fromUrl) {
      const parsed = parseInt(fromUrl);
      if (!Number.isNaN(parsed)) return parsed;
    }
    const stored = localStorage.getItem(STORAGE_KEYS.BNK_CLUSTER);
    return stored ? parseInt(stored) : null;
  });

  const { data: clusters = [], isLoading: isLoadingClusters } =
    useProjectClusters(selectedProject ?? 0, {
      pollingEnabled: false,
    });

  // Per-cluster BNK install/version/pods for the "All Clusters" table.
  const { data: bnkConsumption, isLoading: bnkConsumptionLoading } =
    useBnkConsumption({ enabled: selectedCluster === null });
  const bnkByCluster = useMemo(
    () =>
      new Map((bnkConsumption?.clusters ?? []).map((c) => [c.cluster_id, c])),
    [bnkConsumption],
  );
  const { states: connectivityStates } = useConnectivity();
  const isClusterOffline = useCallback(
    (clusterId: number) =>
      bnkByCluster.get(clusterId)?.reachable === false ||
      connectivityStates[reachabilityKey("cluster", clusterId)]?.state ===
        "unreachable",
    [bnkByCluster, connectivityStates],
  );

  // Auto-resolve project from cluster (e.g. navigating from Fleet with only cluster ID)
  useEffect(() => {
    if (selectedCluster && !selectedProject && allClusters.length > 0) {
      const match = allClusters.find((c) => c.id === selectedCluster);
      if (match?.project_id) {
        setSelectedProject(match.project_id);
      }
    }
  }, [selectedCluster, selectedProject, allClusters]);

  const visibleClusters = useMemo(() => {
    if (!selectedProject) return allClusters;
    return allClusters.filter(
      (cluster) => cluster.project_id === selectedProject,
    );
  }, [selectedProject, allClusters]);

  const isExplicitAll =
    searchParams.get("cluster") === "all" ||
    searchParams.get("project") === "all";

  useAutoSelectProjectCluster({
    projects,
    allClusters,
    visibleClusters,
    selectedProject,
    selectedCluster,
    setSelectedProject,
    setSelectedCluster,
    enabled: !isExplicitAll,
  });

  const { linkPending } = useLinkedClusterProject(
    Number(searchParams.get("cluster")) || null,
    {
      allClusters,
      allClustersLoaded: allClustersResponse !== undefined,
      visibleClusters,
      selectedProject,
      setSelectedProject,
    },
  );

  // Resource type & sidebar state
  const [selectedResourceType, setSelectedResourceType] = useState<string>(
    () => {
      const fromUrl = mapParamToViewOrResource(
        searchParams.get("view") ||
          searchParams.get("resource") ||
          searchParams.get("tab"),
      );
      if (fromUrl) {
        if (fromUrl === VIEW_DPF_INFRA) {
          setTimeout(
            () => navigate("/infrastructure?tab=dpus", { replace: true }),
            0,
          );
          return VIEW_TOPOLOGY;
        }
        if (fromUrl === VIEW_AI_ANALYZERS) {
          setTimeout(() => navigate("/ai/llm-router", { replace: true }), 0);
          return VIEW_TOPOLOGY;
        }
        if (isA2AView(fromUrl)) {
          setTimeout(() => navigate("/ai/agents", { replace: true }), 0);
          return VIEW_TOPOLOGY;
        }
        return fromUrl;
      }

      const initialView = localStorage.getItem("bnk-forge-bnk-initial-view");
      if (initialView) {
        localStorage.removeItem("bnk-forge-bnk-initial-view");
        // DPF moved to Infrastructure — redirect if deep-link targets it
        if (initialView === VIEW_DPF_INFRA) {
          setTimeout(
            () => navigate("/infrastructure?tab=dpus", { replace: true }),
            0,
          );
          return VIEW_HEALTH;
        }
        if (initialView === VIEW_AI_ANALYZERS) {
          setTimeout(() => navigate("/ai/llm-router", { replace: true }), 0);
          return VIEW_HEALTH;
        }
        if (isA2AView(initialView)) {
          setTimeout(() => navigate("/ai/agents", { replace: true }), 0);
          return VIEW_HEALTH;
        }
        return initialView;
      }
      return VIEW_HEALTH;
    },
  );
  const [searchQuery, setSearchQuery] = useState(() => {
    return searchParams.get("name") || searchParams.get("search") || "";
  });
  const debouncedSearch = useDebounce(searchQuery, DEBOUNCE_MS.SEARCH);
  const [selectedNamespace, setSelectedNamespace] = useState<string>(() => {
    return searchParams.get("namespace") || "all";
  });

  // Sync state when URL searchParams change
  useEffect(() => {
    const urlCluster = searchParams.get("cluster");
    if (urlCluster === "all") {
      setSelectedCluster((prev) => (prev !== null ? null : prev));
    } else if (urlCluster) {
      const parsed = parseInt(urlCluster);
      if (!Number.isNaN(parsed)) {
        setSelectedCluster((prev) => (prev !== parsed ? parsed : prev));
      }
    }
    const urlProject = searchParams.get("project");
    if (urlProject === "all") {
      setSelectedProject((prev) => (prev !== null ? null : prev));
    } else if (urlProject) {
      const parsed = parseInt(urlProject);
      if (!Number.isNaN(parsed)) {
        setSelectedProject((prev) => (prev !== parsed ? parsed : prev));
      }
    }
    const targetViewOrResource = mapParamToViewOrResource(
      searchParams.get("view") ||
        searchParams.get("resource") ||
        searchParams.get("tab"),
    );
    if (targetViewOrResource) {
      if (targetViewOrResource === VIEW_AI_ANALYZERS) {
        navigate("/ai/llm-router", { replace: true });
        return;
      }
      if (isA2AView(targetViewOrResource)) {
        navigate("/ai/agents", { replace: true });
        return;
      }
      setSelectedResourceType((prev) =>
        prev !== targetViewOrResource ? targetViewOrResource : prev,
      );
    }
    const urlNs = searchParams.get("namespace");
    if (urlNs) {
      setSelectedNamespace((prev) => (prev !== urlNs ? urlNs : prev));
    }
    const urlName = searchParams.get("name") || searchParams.get("search");
    if (urlName !== null && urlName !== undefined) {
      setSearchQuery((prev) => (prev !== urlName ? urlName : prev));
    }
  }, [searchParams, navigate]);

  // Selected resource for detail panel
  const [selectedResource, setSelectedResource] = useState<K8sResource | null>(
    null,
  );

  // Dialog state
  const [describeDialogOpen, setDescribeDialogOpen] = useState(false);
  const [resourceToDescribe, setResourceToDescribe] =
    useState<K8sResource | null>(null);
  const [deleteDialogOpen, setDeleteDialogOpen] = useState(false);
  const [resourceToDelete, setResourceToDelete] = useState<K8sResource | null>(
    null,
  );
  const [editDialogOpen, setEditDialogOpen] = useState(false);
  const [resourceToEdit, setResourceToEdit] = useState<K8sResource | null>(
    null,
  );
  const [createDialogOpen, setCreateDialogOpen] = useState(false);
  const [iRuleViewerOpen, setIRuleViewerOpen] = useState(false);
  const [iRuleResource, setIRuleResource] = useState<K8sResource | null>(null);

  // Topology-selected resource (shown as overlay detail panel in topology view)
  const [topologySelectedResource, setTopologySelectedResource] =
    useState<K8sResource | null>(null);
  const [topologyLoading, setTopologyLoading] = useState(false);

  // Search input ref for keyboard shortcut
  const searchInputRef = useRef<HTMLInputElement>(null);

  useKeyboardShortcuts([
    {
      key: "/",
      action: (e) => {
        e.preventDefault();
        searchInputRef.current?.focus();
      },
      allowInInput: true,
    },
  ]);

  // Persist selections to localStorage
  useEffect(() => {
    if (selectedProject !== null) {
      localStorage.setItem(
        STORAGE_KEYS.BNK_PROJECT,
        selectedProject.toString(),
      );
    } else {
      localStorage.removeItem(STORAGE_KEYS.BNK_PROJECT);
    }
  }, [selectedProject]);

  useEffect(() => {
    if (selectedCluster !== null) {
      localStorage.setItem(
        STORAGE_KEYS.BNK_CLUSTER,
        selectedCluster.toString(),
      );
    } else {
      localStorage.removeItem(STORAGE_KEYS.BNK_CLUSTER);
    }
  }, [selectedCluster]);

  // Keep cluster selection valid: if cluster isn't in selected project, clear project (widen)
  // rather than wiping the shared cluster scope across the app (B-1 fix)
  useEffect(() => {
    if (linkPending || isLoadingClusters) return;
    if (selectedCluster === null) return;
    if (selectedProject && selectedCluster && visibleClusters.length > 0) {
      const clusterExistsInProject = visibleClusters.some(
        (c) => c.id === selectedCluster,
      );
      if (!clusterExistsInProject) {
        setSelectedProject(null);
        localStorage.removeItem(STORAGE_KEYS.BNK_PROJECT);
      }
    }
  }, [
    linkPending,
    isLoadingClusters,
    selectedProject,
    visibleClusters,
    selectedCluster,
    clusters,
  ]);

  // Defense-in-depth: don't fire K8s queries for an unreachable cluster.
  // The wrapping ConnectivityGate already swaps the UI for an offline banner,
  // but the queries below would still try to run if not gated here.
  const clusterReachable = useClusterReachable(selectedCluster ?? undefined);

  const resolvedNamespace =
    selectedNamespace === "all" ? undefined : selectedNamespace;

  // Prefetch the unified BNK data bundle in the background while the user is
  // on any BNK tab. It shares the cache entry of every insight view (Health,
  // Traffic Flow, Topology, Policy), so tab switching feels instant.
  const { data: bnkData } = useBnkData(
    selectedCluster ?? 0,
    { namespace: resolvedNamespace },
    { enabled: !!selectedCluster && clusterReachable, pollingEnabled: false },
  );

  // CRD discovery — drives dynamic category merging (#140)
  const { data: crdsData } = useCrds(selectedCluster ?? 0, {
    enabled: !!selectedCluster && clusterReachable,
    group: BNK_CRD_GROUPS,
  });

  const detectedBnkVersion = useMemo(() => {
    const cneVer = (
      bnkData?.health as
        | { dataPlane?: { cneInstance?: { version?: string } } }
        | undefined
    )?.dataPlane?.cneInstance?.version;
    return (
      cneVer ??
      (selectedCluster ? bnkByCluster.get(selectedCluster)?.bnk_version : null)
    );
  }, [bnkData?.health, selectedCluster, bnkByCluster]);

  const is24Plus = useMemo(
    () => isBnk24Cluster(crdsData?.crds ?? [], detectedBnkVersion),
    [crdsData?.crds, detectedBnkVersion],
  );

  const liveResourceKeys = useMemo(() => {
    const keys = new Set<string>();
    const health = bnkData?.health as
      | {
          cneManifest?: { name?: string } | null;
          networking?: {
            vlans?: { total?: number };
            egress?: { configured?: boolean };
            infra?: { total?: number };
            gatewaySettings?: number;
            egressGateways?: number;
          };
        }
      | undefined;
    if ((health?.networking?.vlans?.total ?? 0) > 0) keys.add("f5spkvlan");
    if (health?.networking?.egress?.configured) keys.add("f5spkegress");
    if ((health?.networking?.infra?.total ?? 0) > 0) keys.add("infra");
    if ((health?.networking?.gatewaySettings ?? 0) > 0) {
      keys.add("gatewaysettings");
    }
    if ((health?.networking?.egressGateways ?? 0) > 0) keys.add("egressgateway");
    if (health?.cneManifest?.name) keys.add("cnemanifest");
    for (const assoc of bnkData?.policyAssociations ?? []) {
      const k = (assoc as { policy_kind?: string; kind?: string }).policy_kind;
      if (k) keys.add(k.toLowerCase());
    }
    return keys;
  }, [bnkData?.health, bnkData?.policyAssociations]);

  const discoveredCategories = useMemo(
    () =>
      buildBnkCategories(crdsData?.crds ?? [], {
        bnkVersion: detectedBnkVersion,
        liveResourceKeys,
      }),
    [crdsData?.crds, detectedBnkVersion, liveResourceKeys],
  );

  // Re-align generic URL aliases (securitypolicy / networkpolicy) once 2.4+ CRD discovery resolves
  useEffect(() => {
    if (!is24Plus) return;
    const raw =
      searchParams.get("view") ||
      searchParams.get("resource") ||
      searchParams.get("tab");
    if (!raw) return;
    const remapped = mapParamToViewOrResource(raw, true);
    if (
      remapped &&
      remapped !== selectedResourceType &&
      (raw.toLowerCase() === "securitypolicy" ||
        raw.toLowerCase() === "networkpolicy" ||
        raw.toLowerCase() === "egress" ||
        raw.toLowerCase() === "l4route")
    ) {
      setSelectedResourceType(remapped);
    }
  }, [is24Plus, searchParams, selectedResourceType]);

  const selectedCrdInfo = useMemo(() => {
    const crds = crdsData?.crds ?? [];
    const target = selectedResourceType.toLowerCase();
    return (
      crds.find(
        (c) =>
          c.name.toLowerCase() === target ||
          c.plural.toLowerCase() === target ||
          c.kind.toLowerCase() === target,
      ) ?? null
    );
  }, [crdsData?.crds, selectedResourceType]);

  // Fetch resources
  const {
    data: resources,
    isLoading: resourcesLoading,
    error: resourcesError,
    isFetching: isRefreshing,
  } = useQuery({
    queryKey: [
      "bnk-resources",
      selectedCluster,
      selectedResourceType,
      selectedNamespace,
    ],
    queryFn: () =>
      api.getClusterResources(selectedCluster!, selectedResourceType, {
        namespace: selectedNamespace === "all" ? undefined : selectedNamespace,
      }),
    enabled:
      !!selectedCluster &&
      !!selectedResourceType &&
      !isSpecialView(selectedResourceType) &&
      clusterReachable,
    staleTime: 30000,
    placeholderData: keepPreviousForScope(
      selectedCluster,
      selectedResourceType,
      selectedNamespace,
    ),
  });

  const { data: namespacesResponse } = useClusterNamespaces(
    selectedCluster || 0,
    {
      enabled: !!selectedCluster && clusterReachable,
    },
  );
  const namespaces = namespacesResponse?.namespaces || [];

  const bnkFetchingCount = useIsFetching({
    predicate: (query) => {
      const key = query.queryKey;
      return (
        (key[0] === "k8s" &&
          key[1] === "clusters" &&
          key[2] === selectedCluster) ||
        (key[0] === "bnk-resources" && key[1] === selectedCluster) ||
        key[0] === "runbooks" ||
        key[0] === "tmm-debug" ||
        key[0] === "qkview" ||
        key[0] === "licensing"
      );
    },
  });
  const isRefreshingAny = isRefreshing || bnkFetchingCount > 0;

  // Filter resources by search
  const filteredResources: K8sResource[] = (resources?.resources?.filter(
    (resource: K8sResource) => {
      return (
        !debouncedSearch ||
        resource.metadata?.name
          ?.toLowerCase()
          .includes(debouncedSearch.toLowerCase())
      );
    },
  ) ?? []) as K8sResource[];

  // ---------------------------------------------------------------------------
  // Handlers
  // ---------------------------------------------------------------------------

  const handleSelectResourceType = (type: string) => {
    setSelectedResourceType(type);
    setSelectedResource(null);
    setTopologySelectedResource(null);
  };

  // The active top-level category drives the header tabs + the (flat) sidebar.
  // Derived from the current selection so deep-links / programmatic nav keep
  // the right tab lit without a separate state to sync.
  const activeCategory = useMemo(() => {
    if (selectedResourceType === VIEW_HEALTH) return "Overview";
    const found = discoveredCategories.find((c) =>
      c.items.some((i) => i.key === selectedResourceType),
    );
    return found?.category ?? "Overview";
  }, [selectedResourceType, discoveredCategories]);

  const handleSelectCategory = (category: string) => {
    if (category === "Overview") {
      handleSelectResourceType(VIEW_HEALTH);
      return;
    }
    const cat = discoveredCategories.find((c) => c.category === category);
    if (cat && cat.items.length > 0) {
      const firstNonOverviewItem =
        category === "Health & Diagnostics"
          ? (cat.items.find((i) => i.key !== VIEW_HEALTH) ?? cat.items[0])
          : cat.items[0];
      handleSelectResourceType(firstNonOverviewItem.key);
    }
  };

  const handleRefresh = () => {
    if (!selectedCluster) return;
    // Invalidate ALL queries related to this cluster:
    //   - 'bnk-resources' → resource list views (gateways, routes, policies, etc.)
    //   - 'k8s/clusters/N' → special views (health, topology, policy-map, upgrade, etc.)
    //   - 'runbooks' → diagnostics runbook definitions
    //   - 'tmm-debug' → TMM debug pod discovery
    //   - 'qkview' → QKView operations
    //   - 'licensing' → BNK licensing status
    queryClient.invalidateQueries({ queryKey: ["bnk-resources"] });
    queryClient.invalidateQueries({
      queryKey: ["k8s", "clusters", selectedCluster],
    });
    queryClient.invalidateQueries({ queryKey: ["runbooks"] });
    queryClient.invalidateQueries({ queryKey: ["tmm-debug"] });
    queryClient.invalidateQueries({ queryKey: ["qkview"] });
    void refreshLicensing(queryClient, selectedCluster);
    // Last, so its forced BNK data fetch is not cancelled by the broader invalidations above.
    refreshBnkData(queryClient, selectedCluster);
  };

  const handleDescribe = (resource: K8sResource) => {
    setResourceToDescribe(resource);
    setDescribeDialogOpen(true);
  };

  const handleEdit = (resource: K8sResource) => {
    setResourceToEdit(resource);
    setEditDialogOpen(true);
  };

  const handleDelete = (resource: K8sResource) => {
    setResourceToDelete(resource);
    setDeleteDialogOpen(true);
  };

  const handleNavigateView = (viewKey: string) => {
    const normalizedKey = viewKey.replace(/^view:/, "view-");
    if (normalizedKey === VIEW_AI_ANALYZERS) {
      navigate("/ai/llm-router");
      return;
    }
    if (
      normalizedKey === VIEW_A2A_DISCOVERY ||
      normalizedKey === VIEW_A2A_TEMPLATES ||
      normalizedKey === VIEW_A2A_IRULE_LIBRARY ||
      normalizedKey === VIEW_A2A_REFERENCE
    ) {
      navigate("/ai/agents");
      return;
    }
    setSelectedResourceType(normalizedKey);
    setSelectedResource(null);
  };

  const handleOpenDialog = (dialogKey: string, resource: K8sResource) => {
    if (dialogKey === "irule-viewer") {
      setIRuleResource(resource);
      setIRuleViewerOpen(true);
    }
  };

  // Handle topology resource selection — fetch full resource and show detail panel
  const handleTopologySelect = async (selection: TopologyResourceSelection) => {
    if (!selectedCluster) return;
    setTopologyLoading(true);
    try {
      // Map kind to the API resource type key (lowercase)
      const resourceType =
        selection.resourceType || selection.kind.toLowerCase();
      const result = await api.getClusterResources(
        selectedCluster,
        resourceType,
        {
          namespace: selection.namespace,
        },
      );
      const match = result.resources?.find(
        (r: K8sResource) => r.metadata?.name === selection.name,
      );
      if (match) {
        setTopologySelectedResource(match);
      } else {
        notify.error(
          "Resource not found",
          `Could not find ${selection.kind} "${selection.name}" in namespace "${selection.namespace}"`,
          { category: "cluster" },
        );
      }
    } catch (error: unknown) {
      const parsed = parseApiError(error);
      notify.error("Failed to load resource", parsed.message, {
        category: "cluster",
      });
    } finally {
      setTopologyLoading(false);
    }
  };

  // Export config
  const [isExporting, setIsExporting] = useState(false);

  const handleExportConfig = async (format: "yaml" | "json") => {
    if (!selectedCluster) return;
    setIsExporting(true);
    try {
      if (format === "yaml") {
        const blob = await api.exportClusterConfig(selectedCluster);
        const url = window.URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        const cluster = clusters.find((c) => c.id === selectedCluster);
        const timestamp = new Date()
          .toISOString()
          .replace(/[:.]/g, "-")
          .slice(0, 19);
        a.download = `bnk-config-${cluster?.name || selectedCluster}-${timestamp}.yaml`;
        document.body.appendChild(a);
        a.click();
        window.URL.revokeObjectURL(url);
        document.body.removeChild(a);
        notify.success("BNK configuration exported as YAML", undefined, {
          category: "cluster",
        });
      } else {
        const config = await api.exportClusterConfigJson(selectedCluster);
        const blob = new Blob([JSON.stringify(config, null, 2)], {
          type: "application/json",
        });
        const url = window.URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        const cluster = clusters.find((c) => c.id === selectedCluster);
        const timestamp = new Date()
          .toISOString()
          .replace(/[:.]/g, "-")
          .slice(0, 19);
        a.download = `bnk-config-${cluster?.name || selectedCluster}-${timestamp}.json`;
        document.body.appendChild(a);
        a.click();
        window.URL.revokeObjectURL(url);
        document.body.removeChild(a);
        notify.success("BNK configuration exported as JSON", undefined, {
          category: "cluster",
        });
      }
    } catch (error: unknown) {
      const parsed = parseApiError(error);
      notify.error("Export failed", parsed.message, { category: "cluster" });
    } finally {
      setIsExporting(false);
    }
  };

  // ---------------------------------------------------------------------------
  // Resource list view content (non-special views)
  // ---------------------------------------------------------------------------

  const renderResourceListContent = () => (
    <div className="flex-1 flex flex-col overflow-hidden">
      {/* Toolbar */}
      <div
        className={cn(
          "flex items-center justify-between px-4 py-2 border-b",
          borderDefault,
        )}
      >
        <div className="flex items-center gap-2">
          <h2 className="text-sm font-semibold">
            {discoveredCategories
              .find((c) => c.items.find((i) => i.key === selectedResourceType))
              ?.items.find((i) => i.key === selectedResourceType)?.label ||
              selectedResourceType}
            <span className="text-muted-foreground">
              {" "}
              ({filteredResources.length})
            </span>
          </h2>
        </div>
        {canWrite && (
          <Button
            size="sm"
            className="ml-3"
            onClick={() => setCreateDialogOpen(true)}
            disabled={!selectedCluster}
          >
            <Plus className="h-4 w-4 mr-2" />
            Create
          </Button>
        )}
      </div>

      {/* Resource Table */}
      <div className="flex-1 overflow-auto">
        {resourcesLoading ? (
          <div className="p-4">
            <SkeletonTable rows={5} columns={5} />
          </div>
        ) : resourcesError ? (
          <div className="p-4">
            <EmptyState
              icon={AlertTriangle}
              title="Failed to load resources"
              description={parseApiError(resourcesError).message}
            />
          </div>
        ) : filteredResources.length === 0 ? (
          <div className="p-4">{renderContextEmptyState()}</div>
        ) : (
          <F5BNKResourceTable
            resources={filteredResources}
            selectedResource={selectedResource}
            onSelectResource={setSelectedResource}
            onDescribe={handleDescribe}
            onEdit={handleEdit}
            onDelete={handleDelete}
            onNavigateView={handleNavigateView}
            onOpenDialog={handleOpenDialog}
            borderDefault={borderDefault}
            canWrite={canWrite}
          />
        )}
      </div>
    </div>
  );

  /** Context-aware empty states for specific resource types */
  const renderContextEmptyState = () => {
    if (!searchQuery && selectedResourceType === "f5bigfwrulelist") {
      return (
        <div className="max-w-lg mx-auto text-center py-12">
          <List className="h-10 w-10 mx-auto mb-3 text-muted-foreground" />
          <h3 className="text-lg font-semibold mb-2 text-foreground">
            No standalone rule lists
          </h3>
          <p className="text-sm mb-4 text-muted-foreground">
            Firewall rules are defined inline within Firewall Policies. View
            them there, or create a standalone rule list to share rules across
            multiple policies.
          </p>
          <div className="flex justify-center gap-2">
            <Button
              variant="outline"
              size="sm"
              onClick={() => handleSelectResourceType("f5bigfwpolicy")}
            >
              <Shield className="h-4 w-4 mr-2" />
              View Firewall Policies
            </Button>
            {canWrite && (
              <Button size="sm" onClick={() => setCreateDialogOpen(true)}>
                <Plus className="h-4 w-4 mr-2" />
                Create Rule List
              </Button>
            )}
          </div>
        </div>
      );
    }

    // If the backend returned an info message (e.g. CRD not installed), show it
    if (!searchQuery && resources?.info) {
      return (
        <div className="max-w-lg mx-auto text-center py-12">
          <AlertTriangle className="h-10 w-10 mx-auto mb-3 text-warning" />
          <h3 className="text-lg font-semibold mb-2 text-foreground">
            Resource type not available
          </h3>
          <p className="text-sm text-muted-foreground">{resources.info}</p>
        </div>
      );
    }

    if (
      !searchQuery &&
      (selectedResourceType === "f5bigcneaddresslist" ||
        selectedResourceType === "f5bigcneportlist")
    ) {
      const isAddr = selectedResourceType === "f5bigcneaddresslist";
      return (
        <div className="max-w-lg mx-auto text-center py-12">
          <Network className="h-10 w-10 mx-auto mb-3 text-muted-foreground" />
          <h3 className="text-lg font-semibold mb-2 text-foreground">
            No {isAddr ? "address lists" : "port lists"} found
          </h3>
          <p className="text-sm mb-4 text-muted-foreground">
            {isAddr
              ? "Address lists define IP addresses and CIDR ranges used by firewall policies. Create one to reference in your Firewall Policies."
              : "Port lists define port ranges used by firewall policies. Create one to reference in your Firewall Policies."}
          </p>
          <div className="flex justify-center gap-2">
            <Button
              variant="outline"
              size="sm"
              onClick={() => handleSelectResourceType("f5bigfwpolicy")}
            >
              <Shield className="h-4 w-4 mr-2" />
              View Firewall Policies
            </Button>
            {canWrite && (
              <Button size="sm" onClick={() => setCreateDialogOpen(true)}>
                <Plus className="h-4 w-4 mr-2" />
                Create {isAddr ? "Address List" : "Port List"}
              </Button>
            )}
          </div>
        </div>
      );
    }

    if (!searchQuery && selectedResourceType === "f5bigddosglobal") {
      return (
        <div className="max-w-lg mx-auto text-center py-12">
          <ShieldAlert className="h-10 w-10 mx-auto mb-3 text-muted-foreground" />
          <h3 className="text-lg font-semibold mb-2 text-foreground">
            DDoS protection not configured
          </h3>
          <p className="text-sm mb-4 text-muted-foreground">
            Create a DDoS Global configuration to enable network-level flood
            protection with auto-threshold detection and mitigation.
          </p>
          {canWrite && (
            <Button size="sm" onClick={() => setCreateDialogOpen(true)}>
              <Plus className="h-4 w-4 mr-2" />
              Configure DDoS Protection
            </Button>
          )}
        </div>
      );
    }

    return (
      <EmptyState
        icon={Globe}
        title={
          searchQuery
            ? `No resources match "${searchQuery}"`
            : `No ${selectedResourceType} resources found`
        }
        description="Try selecting a different resource type or namespace"
      />
    );
  };

  // ---------------------------------------------------------------------------
  // Render
  // ---------------------------------------------------------------------------

  return (
    <ResourceExplorerLayout>
      {/* Header */}
      <ResourcePageHeader
        title="F5 BNK"
        subtitle="BIG-IP Next for Kubernetes — gateways, policies, and traffic flow"
        projects={projects || []}
        selectedProjectId={selectedProject}
        onProjectChange={(id) => {
          setSelectedProject(id);
          setSelectedCluster(null);
        }}
        clusters={visibleClusters}
        selectedClusterId={selectedCluster}
        allowAllClusters={true}
        onClusterChange={setSelectedCluster}
        namespaces={namespaces}
        selectedNamespace={selectedNamespace}
        onNamespaceChange={setSelectedNamespace}
        searchQuery={searchQuery}
        onSearchChange={setSearchQuery}
        onRefresh={handleRefresh}
        isRefreshing={isRefreshingAny}
      >
        {selectedCluster && !isSpecialView(selectedResourceType) && (
          <Badge variant="outline" className="text-xs h-7">
            <Activity className="h-3 w-3 mr-1" />
            {filteredResources.length} resources
          </Badge>
        )}
        {selectedCluster && (
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button
                variant="outline"
                size="sm"
                className="h-7 text-xs gap-1.5"
                disabled={isExporting}
              >
                <Download
                  className={cn("h-3.5 w-3.5", isExporting && "animate-pulse")}
                />
                Export Config
                <ChevronDown className="h-3 w-3 opacity-50" />
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end">
              <DropdownMenuItem onClick={() => handleExportConfig("yaml")}>
                <FileText className="h-4 w-4 mr-2" />
                Export as YAML
              </DropdownMenuItem>
              <DropdownMenuItem onClick={() => handleExportConfig("json")}>
                <Code className="h-4 w-4 mr-2" />
                Export as JSON
              </DropdownMenuItem>
            </DropdownMenuContent>
          </DropdownMenu>
        )}
      </ResourcePageHeader>

      {/* Main Content */}
      <ResourceExplorerLayout.Body>
        {/* Persistent Flush Left Inner Sub-Sidebar */}
        <CollapsibleInnerSidebar className="w-52 shrink-0 border-r border-border bg-card/30 flex flex-col">
          <ResourceSidebarViewTabs
            aria-label="F5 BNK category"
            active={activeCategory}
            onChange={(cat) => {
              handleSelectCategory(cat);
              if (cat !== "Overview" && !selectedCluster && visibleClusters.length > 0) {
                setSelectedCluster(visibleClusters[0].id);
              }
            }}
            tabs={[
              { key: "Overview", label: "Overview", icon: Activity },
              ...discoveredCategories.map((c) => ({
                key: c.category,
                label: c.category,
                icon: c.icon,
              })),
            ]}
          />
          {activeCategory !== "Overview" && (
            <F5BNKSidebar
              activeCategory={activeCategory}
              selectedResourceType={selectedResourceType}
              onSelectResourceType={(type) => {
                handleSelectResourceType(type);
                if (!selectedCluster && visibleClusters.length > 0) {
                  setSelectedCluster(visibleClusters[0].id);
                }
              }}
              categories={discoveredCategories}
            />
          )}
        </CollapsibleInnerSidebar>

        {/* Center + Detail Panel */}
        {!selectedCluster ? (
          <ResourceExplorerLayout.Content className="p-6 overflow-y-auto">
            <ClusterScopePickerCard
              title="BNK by Cluster"
              description="Select a cluster to open its gateways, policies and topology."
              clusters={visibleClusters}
              onSelectCluster={(id) => setSelectedCluster(id)}
              actionLabel="Open BNK"
              badgeText={(() => {
                if (!bnkConsumption) return undefined;
                const total = visibleClusters.length;
                const offlineCount = visibleClusters.filter((c) =>
                  isClusterOffline(c.id),
                ).length;
                const installedCount = visibleClusters.filter(
                  (c) =>
                    !isClusterOffline(c.id) &&
                    bnkByCluster.get(c.id)?.bnk_installed === true,
                ).length;
                return offlineCount > 0
                  ? `BNK on ${installedCount} of ${total - offlineCount} reachable · ${offlineCount} offline`
                  : `BNK on ${installedCount} of ${total}`;
              })()}
              extraColumnCount={3}
              extraHeaders={
                <>
                  <TableHead className="text-xs font-semibold">BNK</TableHead>
                  <TableHead className="text-xs font-semibold text-right">
                    Pods (CP / DP)
                  </TableHead>
                  <TableHead className="text-xs font-semibold text-right">
                    Nodes
                  </TableHead>
                </>
              }
              renderExtraCells={(cluster) => {
                const bnk = bnkByCluster.get(cluster.id);
                const offline = isClusterOffline(cluster.id);
                const pending = bnkConsumptionLoading ? "…" : "—";
                return (
                  <>
                    <TableCell className="text-xs">
                      {offline ? (
                        <Badge variant="destructive" className="text-2xs">
                          Offline
                        </Badge>
                      ) : !bnk ? (
                        <span className="text-muted-foreground">{pending}</span>
                      ) : bnk.bnk_installed ? (
                        <Badge
                          variant="outline"
                          className="text-2xs bg-success/10 text-success border-success/30"
                        >
                          {bnk.bnk_version
                            ? `v${bnk.bnk_version}`
                            : "Installed"}
                        </Badge>
                      ) : (
                        <span className="text-muted-foreground">
                          Not installed
                        </span>
                      )}
                    </TableCell>
                    <TableCell className="text-xs text-right tabular-nums">
                      {!offline && bnk?.bnk_installed
                        ? `${bnk.control_plane.count} / ${bnk.data_plane.count}`
                        : pending}
                    </TableCell>
                    <TableCell className="text-xs text-right tabular-nums">
                      {bnk?.node_count ?? cluster.node_count ?? pending}
                    </TableCell>
                  </>
                );
              }}
            />
          </ResourceExplorerLayout.Content>
        ) : (
          <>
            {/* Center: Dynamic Content */}
            <ResourceExplorerLayout.Content
              className={cn(
                "flex flex-col",
                isSpecialView(selectedResourceType)
                  ? "overflow-y-auto"
                  : "overflow-hidden",
              )}
            >
              {/* Gate the entire BNK view on cluster reachability — every panel
                  here ultimately reads from the K8s API, so an offline cluster
                  means infinite spinners without this. */}
              <ConnectivityGate
                target={{
                  type: "cluster",
                  id: selectedCluster,
                  displayName: allClusters.find((c) => c.id === selectedCluster)
                    ?.name,
                }}
              >
                {isSpecialView(selectedResourceType) ? (
                  <Suspense fallback={<Skeleton className="m-6 h-64 w-full" />}>
                    {renderSpecialView(selectedResourceType, {
                      clusterId: selectedCluster,
                      namespace: resolvedNamespace,
                      searchQuery: debouncedSearch,
                      selectedResourceName: selectedResource?.metadata?.name,
                      apiGeneration: is24Plus ? "2.4" : "2.3",
                      canWrite,
                      onTopologySelect: handleTopologySelect,
                      onNavigateView: handleNavigateView,
                      onRedirectToFleetDpf: redirectToFleetDpf,
                    })}
                  </Suspense>
                ) : (
                  renderResourceListContent()
                )}
              </ConnectivityGate>
            </ResourceExplorerLayout.Content>

            {/* Right Panel: Resource Details (resource list views + topology click) */}
            <ResourceExplorerLayout.DetailPanel
              open={
                (!!selectedResource && !isSpecialView(selectedResourceType)) ||
                (!!topologySelectedResource &&
                  (selectedResourceType === VIEW_TOPOLOGY ||
                    selectedResourceType === VIEW_CANVAS ||
                    selectedResourceType === VIEW_TRAFFIC_FLOW ||
                    selectedResourceType === VIEW_POLICY_MAP))
              }
            >
              {/* Resource list selection */}
              {selectedResource && !isSpecialView(selectedResourceType) && (
                <F5BNKDetailPanel
                  resource={selectedResource}
                  onClose={() => setSelectedResource(null)}
                  onDescribe={handleDescribe}
                  onEdit={handleEdit}
                  onDelete={handleDelete}
                  onNavigateView={handleNavigateView}
                  onOpenDialog={handleOpenDialog}
                  borderDefault={borderDefault}
                  clusterId={selectedCluster}
                  canWrite={canWrite}
                />
              )}
              {/* Topology / Traffic Flow selection */}
              {topologySelectedResource &&
                (selectedResourceType === VIEW_TOPOLOGY ||
                  selectedResourceType === VIEW_CANVAS ||
                  selectedResourceType === VIEW_TRAFFIC_FLOW ||
                  selectedResourceType === VIEW_POLICY_MAP) && (
                  <F5BNKDetailPanel
                    resource={topologySelectedResource}
                    onClose={() => setTopologySelectedResource(null)}
                    onDescribe={handleDescribe}
                    onEdit={handleEdit}
                    onDelete={handleDelete}
                    onNavigateView={handleNavigateView}
                    onOpenDialog={handleOpenDialog}
                    borderDefault={borderDefault}
                    clusterId={selectedCluster}
                    canWrite={canWrite}
                  />
                )}
              {topologyLoading &&
                (selectedResourceType === VIEW_TOPOLOGY ||
                  selectedResourceType === VIEW_CANVAS ||
                  selectedResourceType === VIEW_TRAFFIC_FLOW ||
                  selectedResourceType === VIEW_POLICY_MAP) && (
                  <div className="flex items-center justify-center py-20">
                    <Activity className="h-5 w-5 animate-spin text-primary mr-2" />
                    <span className="text-sm text-muted-foreground">
                      Loading resource…
                    </span>
                  </div>
                )}
            </ResourceExplorerLayout.DetailPanel>
          </>
        )}
      </ResourceExplorerLayout.Body>

      {/* Dialogs */}
      {selectedCluster && (
        <Suspense fallback={null}>
          {describeDialogOpen && (
            <ResourceDescribeViewer
              open={describeDialogOpen}
              onOpenChange={setDescribeDialogOpen}
              resource={resourceToDescribe}
              clusterId={selectedCluster}
              namespace={resourceToDescribe?.metadata?.namespace}
              resourceType={
                resourceToDescribe
                  ? getResourceTypeKey(resourceToDescribe)
                  : undefined
              }
            />
          )}

          {deleteDialogOpen && (
            <ResourceDeleteDialog
              open={deleteDialogOpen}
              onOpenChange={setDeleteDialogOpen}
              resource={resourceToDelete}
              onConfirm={async () => {
                if (resourceToDelete && selectedCluster) {
                  try {
                    await api.deleteK8sResource(
                      selectedCluster,
                      getResourceTypeKey(resourceToDelete),
                      resourceToDelete.metadata.name,
                      { namespace: resourceToDelete.metadata.namespace },
                    );
                    notify.success(
                      `${resourceToDelete.kind} deleted successfully`,
                      undefined,
                      { category: "cluster" },
                    );
                    setDeleteDialogOpen(false);
                    setResourceToDelete(null);
                    setSelectedResource(null);
                    queryClient.invalidateQueries({
                      queryKey: ["bnk-resources"],
                    });
                    refreshBnkData(queryClient, selectedCluster);
                  } catch (error: unknown) {
                    const parsed = parseApiError(error);
                    notify.error(parsed.title, parsed.message, {
                      category: "cluster",
                    });
                  }
                }
              }}
            />
          )}

          {resourceToEdit && editDialogOpen && (
            <ResourceEditDialog
              open={editDialogOpen}
              onOpenChange={setEditDialogOpen}
              resource={resourceToEdit}
              onSubmit={async (resourceYaml, dryRun) => {
                try {
                  await api.updateK8sResource(
                    selectedCluster,
                    getResourceTypeKey(resourceToEdit),
                    resourceToEdit.metadata.name,
                    {
                      resource_yaml: resourceYaml,
                      namespace: resourceToEdit.metadata.namespace,
                      dry_run: dryRun,
                    },
                  );
                  if (dryRun) {
                    notify.success(
                      "Dry run successful - no changes applied",
                      undefined,
                      { category: "cluster" },
                    );
                  } else {
                    setEditDialogOpen(false);
                    setResourceToEdit(null);
                    queryClient.invalidateQueries({
                      queryKey: ["bnk-resources"],
                    });
                    refreshBnkData(queryClient, selectedCluster);
                  }
                } catch (error: unknown) {
                  const parsed = parseApiError(error);
                  notify.error(parsed.title, parsed.message, {
                    category: "cluster",
                  });
                }
              }}
            />
          )}

          {iRuleResource && iRuleViewerOpen && (
            <F5iRuleViewer
              open={iRuleViewerOpen}
              onOpenChange={setIRuleViewerOpen}
              resource={iRuleResource!}
            />
          )}

          {createDialogOpen && (
            <ResourceCreateDialog
              open={createDialogOpen}
              onOpenChange={setCreateDialogOpen}
              resourceType={selectedResourceType}
              crdInfo={selectedCrdInfo}
              namespace={
                selectedNamespace === "all" ? "default" : selectedNamespace
              }
              onSubmit={async (resourceYaml, dryRun) => {
                try {
                  await api.createK8sResource(
                    selectedCluster,
                    selectedResourceType,
                    {
                      resource_yaml: resourceYaml,
                      namespace:
                        selectedNamespace === "all"
                          ? "default"
                          : selectedNamespace,
                      dry_run: dryRun,
                    },
                  );
                  if (dryRun) {
                    notify.success(
                      "Dry run successful - no changes applied",
                      undefined,
                      { category: "cluster" },
                    );
                  } else {
                    setCreateDialogOpen(false);
                    queryClient.invalidateQueries({
                      queryKey: ["bnk-resources"],
                    });
                    refreshBnkData(queryClient, selectedCluster);
                  }
                } catch (error: unknown) {
                  const parsed = parseApiError(error);
                  notify.error(parsed.title, parsed.message, {
                    category: "cluster",
                  });
                }
              }}
            />
          )}
        </Suspense>
      )}
    </ResourceExplorerLayout>
  );
}
