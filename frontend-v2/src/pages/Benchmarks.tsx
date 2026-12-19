/**
 * Benchmarks Layout & Flat Sub-Routes (Phase 2).
 *
 * Renders a shared <BenchmarkLayout> header (Project/Cluster ClusterPicker,
 * /catalog-style BNK Target Version <Select>, Refresh, Run Benchmark CTA, and
 * <Outlet />), with zero nested InnerSidebar or Setup tabs.
 */
import {
  createContext,
  lazy,
  Suspense,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import {
  Navigate,
  Outlet,
  useLocation,
  useNavigate,
  useParams,
  useSearchParams,
} from "react-router-dom";
import { usePageRefresh } from "@/hooks/usePageRefresh";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { Skeleton } from "@/components/ui/skeleton";
import {
  GitCompare,
  ArrowLeft,
  SearchX,
  LineChart,
  RefreshCw,
  Play,
  AlertTriangle,
} from "lucide-react";

import {
  BenchmarkOverviewTab,
  type LaunchRunOptions,
} from "./BenchmarkOverviewTab";
import type { BenchmarkLaunchResult } from "./BenchmarkLaunchPage";
import {
  deriveRunsViewState,
  derivePrimaryTabState,
  type SetupSection,
} from "./benchmark-runs-view";
import { BnkVersionTargetSelect } from "./benchmark-utils";
import { ClusterPicker } from "@/components/observability/pickers";
import { readClusterScope, writeClusterScope } from "@/hooks/useClusterScope";
import { useClusterBenchmarkReadiness } from "@/hooks/useBenchmarks";
import { useAllClusters } from "@/hooks/useK8sClusters";
import { useDeployableReleases } from "@/hooks/useBareMetal";
import { useConnectivity } from "@/hooks/useConnectivity";
import { reachabilityKey } from "@/lib/api/connectivity";
import { useRole } from "@/hooks/useRole";
import { STORAGE_KEYS } from "@/lib/storage-keys";

const BenchmarkTargetsTab = lazy(() =>
  import("./BenchmarkTargetsTab").then((m) => ({
    default: m.BenchmarkTargetsTab,
  })),
);
const BenchmarkAgentsTab = lazy(() =>
  import("./BenchmarkAgentsTab").then((m) => ({
    default: m.BenchmarkAgentsTab,
  })),
);
const BenchmarkConfigsTab = lazy(() =>
  import("./BenchmarkConfigsTab").then((m) => ({
    default: m.BenchmarkConfigsTab,
  })),
);
const BenchmarkRunsTab = lazy(() =>
  import("./BenchmarkRunsTab").then((m) => ({
    default: m.BenchmarkRunsTab,
  })),
);
const BenchmarkRunDetail = lazy(() =>
  import("./BenchmarkRunDetail").then((m) => ({
    default: m.BenchmarkRunDetail,
  })),
);
const BenchmarkCompareTab = lazy(() =>
  import("./BenchmarkCompareTab").then((m) => ({
    default: m.BenchmarkCompareTab,
  })),
);
const BenchmarkTrendsView = lazy(() =>
  import("./BenchmarkTrendsView").then((m) => ({
    default: m.BenchmarkTrendsView,
  })),
);
const BenchmarkRunGroupView = lazy(() =>
  import("./BenchmarkRunGroupView").then((m) => ({
    default: m.BenchmarkRunGroupView,
  })),
);
const BenchmarkCurvesView = lazy(() =>
  import("./BenchmarkCurvesView").then((m) => ({
    default: m.BenchmarkCurvesView,
  })),
);
const BenchmarkLaunchPage = lazy(() =>
  import("./BenchmarkLaunchPage").then((m) => ({
    default: m.BenchmarkLaunchPage,
  })),
);

function readProjectScopeFromStorage(): number | null {
  try {
    const stored = localStorage.getItem(STORAGE_KEYS.PROJECT_SCOPE);
    if (!stored || stored === "all") return null;
    const parsed = parseInt(stored, 10);
    return Number.isFinite(parsed) && parsed > 0 ? parsed : null;
  } catch {
    return null;
  }
}

function writeProjectScopeToStorage(id: number | null): void {
  try {
    if (id == null) localStorage.removeItem(STORAGE_KEYS.PROJECT_SCOPE);
    else localStorage.setItem(STORAGE_KEYS.PROJECT_SCOPE, String(id));
  } catch {
    // ignore storage errors
  }
}

function parseProjectParam(param: string | null): number | null {
  if (param === "all") return null;
  if (param) {
    const parsed = Number(param);
    return Number.isFinite(parsed) && parsed > 0 ? parsed : null;
  }
  return readProjectScopeFromStorage();
}

function parseClusterParam(param: string | null): number | undefined {
  if (param === "all") return undefined;
  if (param) {
    const parsed = Number(param);
    return Number.isFinite(parsed) && parsed > 0 ? parsed : undefined;
  }
  return readClusterScope() ?? undefined;
}

function buildScopeQuery(
  projectId: number | null,
  clusterId: number | undefined,
  extra?: Record<string, string | undefined>,
): string {
  const sp = new URLSearchParams();
  if (projectId != null) sp.set("project", String(projectId));
  if (clusterId != null) sp.set("cluster", String(clusterId));
  if (extra) {
    for (const [k, v] of Object.entries(extra)) {
      if (v !== undefined && v !== "") sp.set(k, v);
    }
  }
  const qs = sp.toString();
  return qs ? `?${qs}` : "";
}

interface BenchmarkScopeContextValue {
  projectId: number | null;
  selectedClusterId: number | undefined;
  bnkVersionTarget: string;
  detectedBnkVersion: string | null;
  onSelectCluster: (clusterId: number | null | undefined) => void;
  onGoToSetup: (section: SetupSection) => void;
  onGoToRun: (runId: number) => void;
  onGoToRunGroup: (groupId: number) => void;
  onGoToRunsList: () => void;
  onGoToTrends: () => void;
  onGoToCompare: (runIds: number[]) => void;
  onLaunchRun: (opts?: LaunchRunOptions) => void;
}

const BenchmarkScopeContext = createContext<BenchmarkScopeContextValue | null>(
  null,
);

function useBenchmarkScope(): BenchmarkScopeContextValue {
  const ctx = useContext(BenchmarkScopeContext);
  if (!ctx) {
    throw new Error("useBenchmarkScope must be used inside BenchmarkLayout");
  }
  return ctx;
}

/**
 * Index redirector at `/benchmarks`: preserves legacy `?tab=...&section=...&run=...`
 * deep links and otherwise redirects cleanly to `/benchmarks/overview`.
 */
export function BenchmarkLegacyRedirect() {
  const { search } = useLocation();
  return <Navigate to={`/benchmarks/overview${search}`} replace />;
}

export function BenchmarkIndexRedirect() {
  const [searchParams] = useSearchParams();
  const projectId = parseProjectParam(searchParams.get("project"));
  const clusterId = parseClusterParam(searchParams.get("cluster"));
  const runParam = searchParams.get("run");
  const groupParam = searchParams.get("group");
  const compareParam = searchParams.get("compare");
  const viewParam = searchParams.get("view");

  let to = `/benchmarks/overview${buildScopeQuery(projectId, clusterId)}`;
  if (runParam) {
    to = `/benchmarks/runs/${encodeURIComponent(runParam)}${buildScopeQuery(projectId, clusterId)}`;
  } else if (groupParam) {
    to = `/benchmarks/groups/${encodeURIComponent(groupParam)}${buildScopeQuery(projectId, clusterId)}`;
  } else if (compareParam) {
    to = `/benchmarks/compare${buildScopeQuery(projectId, clusterId, { compare: compareParam })}`;
  } else if (viewParam === "trends" || viewParam === "curves") {
    to = `/benchmarks/runs${buildScopeQuery(projectId, clusterId, { view: viewParam, groups: searchParams.get("groups") ?? undefined })}`;
  } else {
    const { primaryTab, setupSection } = derivePrimaryTabState(searchParams);
    if (primaryTab === "runs") {
      to = `/benchmarks/runs${buildScopeQuery(projectId, clusterId)}`;
    } else if (primaryTab === "setup") {
      const dest =
        setupSection === "agents"
          ? "/benchmarks/agents"
          : setupSection === "configs"
            ? "/benchmarks/blueprints"
            : "/benchmarks/targets";
      to = `${dest}${buildScopeQuery(projectId, clusterId)}`;
    }
  }
  return <Navigate to={to} replace />;
}

export function BenchmarkOverviewRoute() {
  const {
    projectId,
    selectedClusterId,
    onSelectCluster,
    onGoToSetup,
    onGoToRun,
    onGoToRunsList,
    onGoToTrends,
    onGoToCompare,
    onLaunchRun,
  } = useBenchmarkScope();

  return (
    <BenchmarkOverviewTab
      onGoToSetup={onGoToSetup}
      onGoToRun={onGoToRun}
      onGoToRunsList={onGoToRunsList}
      onGoToTrends={onGoToTrends}
      onGoToCompare={onGoToCompare}
      onLaunchRun={onLaunchRun}
      selectedClusterId={selectedClusterId}
      projectId={projectId}
      onSelectCluster={onSelectCluster}
    />
  );
}

export function BenchmarkTargetsRoute() {
  const { projectId, selectedClusterId, bnkVersionTarget, onLaunchRun } =
    useBenchmarkScope();
  return (
    <Suspense fallback={<Skeleton className="h-64 w-full" />}>
      <BenchmarkTargetsTab
        selectedClusterId={selectedClusterId}
        projectId={projectId}
        bnkVersionTarget={bnkVersionTarget}
        onLaunchTarget={(clusterId, targetId) =>
          onLaunchRun({ clusterId, targetId })
        }
      />
    </Suspense>
  );
}

export function BenchmarkBlueprintsRoute() {
  const {
    projectId,
    selectedClusterId,
    bnkVersionTarget,
    detectedBnkVersion,
    onLaunchRun,
  } = useBenchmarkScope();
  return (
    <Suspense fallback={<Skeleton className="h-64 w-full" />}>
      <BenchmarkConfigsTab
        selectedClusterId={selectedClusterId}
        projectId={projectId}
        bnkVersionTarget={bnkVersionTarget}
        detectedBnkVersion={detectedBnkVersion}
        onRunBlueprint={(bpKey) => onLaunchRun({ blueprintKey: bpKey })}
      />
    </Suspense>
  );
}

export function BenchmarkLaunchRoute() {
  const {
    projectId,
    selectedClusterId,
    bnkVersionTarget,
    onSelectCluster,
    onGoToRun,
    onGoToRunGroup,
    onGoToCompare,
  } = useBenchmarkScope();
  const navigate = useNavigate();

  const handleLaunched = useCallback(
    (result: BenchmarkLaunchResult) => {
      if (result.compareRunIds && result.compareRunIds.length >= 2) {
        onGoToCompare(result.compareRunIds);
      } else if (result.runId != null) {
        onGoToRun(result.runId);
      } else if (result.groupId != null) {
        onGoToRunGroup(result.groupId);
      }
    },
    [onGoToCompare, onGoToRun, onGoToRunGroup],
  );

  return (
    <Suspense fallback={<Skeleton className="h-64 w-full" />}>
      <BenchmarkLaunchPage
        projectId={projectId}
        selectedClusterId={selectedClusterId}
        initialBnkVersionTarget={bnkVersionTarget}
        onSelectCluster={onSelectCluster}
        onLaunched={handleLaunched}
        onCancel={() =>
          navigate(
            `/benchmarks/overview${buildScopeQuery(projectId, selectedClusterId)}`,
          )
        }
      />
    </Suspense>
  );
}

export function BenchmarkAgentsRoute() {
  const { projectId, selectedClusterId } = useBenchmarkScope();
  return (
    <Suspense fallback={<Skeleton className="h-64 w-full" />}>
      <BenchmarkAgentsTab
        selectedClusterId={selectedClusterId}
        projectId={projectId}
      />
    </Suspense>
  );
}

export function BenchmarkRunsRoute() {
  const {
    projectId,
    selectedClusterId,
    onGoToRun,
    onGoToRunGroup,
    onGoToRunsList,
    onGoToTrends,
    onGoToCompare,
  } = useBenchmarkScope();
  const params = useParams<{ runId?: string; groupId?: string }>();
  const location = useLocation();
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();

  const [proxyFilter, setProxyFilter] = useState("");
  const [statusFilter, setStatusFilter] = useState("");
  const [searchQuery, setSearchQuery] = useState("");
  const [pendingCompareIds, setPendingCompareIds] = useState<number[]>([]);

  const effectiveParams = useMemo(() => {
    const merged = new URLSearchParams(searchParams);
    if (params.runId) merged.set("run", params.runId);
    if (params.groupId) merged.set("group", params.groupId);
    if (
      location.pathname === "/benchmarks/compare" &&
      !merged.has("compare")
    ) {
      merged.set("compare", "");
    }
    return merged;
  }, [searchParams, params.runId, params.groupId, location.pathname]);

  const {
    subView,
    selectedRunId,
    compareRunIds,
    selectedGroupId,
    curveGroupIds,
  } = deriveRunsViewState(effectiveParams);

  const goToCurves = useCallback(
    (ids: number[]) => {
      navigate(
        `/benchmarks/runs${buildScopeQuery(projectId, selectedClusterId, {
          view: "curves",
          groups: ids.length ? ids.join(",") : undefined,
        })}`,
      );
    },
    [navigate, projectId, selectedClusterId],
  );

  const toggleCompare = useCallback((id: number) => {
    setPendingCompareIds((prev) =>
      prev.includes(id) ? prev.filter((r) => r !== id) : [...prev, id],
    );
  }, []);

  return (
    <Suspense fallback={<Skeleton className="h-64 w-full" />}>
      {subView === "detail" ? (
        selectedRunId == null ? (
          <EmptyState
            icon={SearchX}
            title="Invalid run id"
            description="The run id in the URL isn't valid."
            action={{
              label: "Back to runs",
              onClick: onGoToRunsList,
              variant: "outline",
            }}
          />
        ) : (
          <BenchmarkRunDetail
            runId={selectedRunId}
            onBack={onGoToRunsList}
            onCompare={onGoToCompare}
          />
        )
      ) : subView === "group" ? (
        selectedGroupId == null ? (
          <EmptyState
            icon={SearchX}
            title="Invalid run-group id"
            description="The run-group id in the URL isn't valid."
            action={{
              label: "Back to runs",
              onClick: onGoToRunsList,
              variant: "outline",
            }}
          />
        ) : (
          <div className="space-y-4">
            <div className="flex items-center justify-between gap-2">
              <Button
                variant="ghost"
                size="sm"
                className="gap-1.5"
                onClick={onGoToRunsList}
              >
                <ArrowLeft className="h-3.5 w-3.5" />
                Back to runs
              </Button>
              <Button
                variant="outline"
                size="sm"
                className="gap-1.5"
                onClick={() => goToCurves([selectedGroupId])}
              >
                <LineChart className="h-3.5 w-3.5" />
                Load curves
              </Button>
            </div>
            <BenchmarkRunGroupView groupId={selectedGroupId} />
          </div>
        )
      ) : subView === "compare" ? (
        <div className="space-y-4">
          <Button
            variant="ghost"
            size="sm"
            className="gap-1.5"
            onClick={onGoToRunsList}
          >
            <ArrowLeft className="h-3.5 w-3.5" />
            Back to runs
          </Button>
          {compareRunIds.length >= 2 ? (
            <BenchmarkCompareTab runIds={compareRunIds} />
          ) : (
            <EmptyState
              icon={GitCompare}
              title="Nothing to compare"
              description="Pick at least 2 runs from the Runs list to compare them side-by-side."
              action={{
                label: "Back to runs",
                onClick: onGoToRunsList,
                variant: "outline",
              }}
            />
          )}
        </div>
      ) : subView === "curves" ? (
        <div className="space-y-4">
          <Button
            variant="ghost"
            size="sm"
            className="gap-1.5"
            onClick={onGoToRunsList}
          >
            <ArrowLeft className="h-3.5 w-3.5" />
            Back to runs
          </Button>
          <BenchmarkCurvesView
            groupIds={curveGroupIds}
            onGroupIdsChange={goToCurves}
            selectedClusterId={selectedClusterId}
            projectId={projectId}
          />
        </div>
      ) : subView === "trends" ? (
        <div className="space-y-4">
          <Button
            variant="ghost"
            size="sm"
            className="gap-1.5"
            onClick={onGoToRunsList}
          >
            <ArrowLeft className="h-3.5 w-3.5" />
            Back to runs
          </Button>
          <BenchmarkTrendsView
            selectedClusterId={selectedClusterId}
            projectId={projectId}
          />
        </div>
      ) : (
        <BenchmarkRunsTab
          proxyFilter={proxyFilter}
          onProxyFilterChange={setProxyFilter}
          statusFilter={statusFilter}
          onStatusFilterChange={setStatusFilter}
          searchQuery={searchQuery}
          onSearchChange={setSearchQuery}
          onSelectRun={onGoToRun}
          onSelectGroup={onGoToRunGroup}
          compareRunIds={pendingCompareIds}
          onToggleCompare={toggleCompare}
          onCompare={() => onGoToCompare(pendingCompareIds)}
          onViewTrends={onGoToTrends}
          onViewCurves={() => goToCurves([])}
          selectedClusterId={selectedClusterId}
          projectId={projectId}
        />
      )}
    </Suspense>
  );
}

const VIEW_HEADERS: Record<string, { title: string; subtitle: string }> = {
  overview: {
    title: "Overview & Fleet",
    subtitle:
      "Multi-cluster F5 BNK, F5EPP & AI Gateway readiness and live LLM inference telemetry.",
  },
  runs: {
    title: "Runs & Compare",
    subtitle:
      "Inspect individual runs, compare F5EPP vs baseline routing, and analyze latency curves.",
  },
  targets: {
    title: "Targets & Routing",
    subtitle:
      "Configure LLM targets, wire Native F5 BNK / F5EPP / AI Gateway routes, and run 3-step preflight validation.",
  },
  blueprints: {
    title: "Blueprints",
    subtitle:
      "Curated F5 BNK, F5EPP & AI Gateway benchmark blueprints and reusable aiperf workload profiles.",
  },
  agents: {
    title: "Load Agents",
    subtitle:
      "Deploy zero-SSH In-Cluster Load Agents or manage external SSH load-generator hosts.",
  },
  run: {
    title: "Launch Benchmark",
    subtitle:
      "Linear end-to-end launcher: pick a cluster agent, target or CPU-only GPU simulator, and blueprint.",
  },
};

export default function Benchmarks() {
  const { isOperator: canWrite } = useRole();
  const { states: connectivityStates } = useConnectivity();
  const { data: clustersData } = useAllClusters();
  const { data: releases = [] } = useDeployableReleases();
  const location = useLocation();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();

  const [bnkVersionTarget, setBnkVersionTarget] = useState<string>("auto");

  const projectParam = searchParams.get("project");
  const clusterParam = searchParams.get("cluster");

  const [projectId, setProjectId] = useState<number | null>(() =>
    parseProjectParam(projectParam),
  );
  const [selectedClusterId, setSelectedClusterId] = useState<
    number | undefined
  >(() => parseClusterParam(clusterParam));

  const prevParamsRef = useRef({ projectParam, clusterParam });

  // Sync URL ?project=&cluster= bidirectionally with scope state & localStorage,
  // preserving active scope across sidebar sub-route clicks (/benchmarks/*).
  useEffect(() => {
    const prev = prevParamsRef.current;
    prevParamsRef.current = { projectParam, clusterParam };

    let nextProj = projectId;
    let nextCluster = selectedClusterId;

    if (projectParam !== prev.projectParam && projectParam !== null) {
      nextProj = parseProjectParam(projectParam);
      setProjectId(nextProj);
      writeProjectScopeToStorage(nextProj);
    }
    if (clusterParam !== prev.clusterParam && clusterParam !== null) {
      nextCluster = parseClusterParam(clusterParam);
      setSelectedClusterId(nextCluster);
      writeClusterScope(nextCluster ?? null);
    }

    if (nextProj != null && nextCluster != null) {
      const found = (clustersData?.clusters ?? []).find(
        (c) => c.id === nextCluster,
      );
      if (found && found.project_id !== nextProj) {
        nextCluster = undefined;
        setSelectedClusterId(undefined);
        writeClusterScope(null);
      }
    }

    if (location.pathname === "/benchmarks") return;

    const next = new URLSearchParams(searchParams);
    let changed = false;

    if (projectParam === "all" || (projectParam !== null && nextProj == null)) {
      next.delete("project");
      changed = true;
    } else if (projectParam === null && nextProj != null) {
      next.set("project", String(nextProj));
      changed = true;
    }

    if (
      clusterParam === "all" ||
      (clusterParam !== null && nextCluster == null)
    ) {
      next.delete("cluster");
      changed = true;
    } else if (clusterParam === null && nextCluster != null) {
      next.set("cluster", String(nextCluster));
      changed = true;
    }

    if (changed) {
      setSearchParams(next, { replace: true });
    }
  }, [
    location.pathname,
    projectParam,
    clusterParam,
    projectId,
    selectedClusterId,
    clustersData?.clusters,
    searchParams,
    setSearchParams,
  ]);

  const handleProjectChange = useCallback(
    (nextProjectId: number | null) => {
      setProjectId(nextProjectId);
      writeProjectScopeToStorage(nextProjectId);

      const currentCluster =
        selectedClusterId != null
          ? (clustersData?.clusters ?? []).find(
              (c) => c.id === selectedClusterId,
            )
          : undefined;
      const mismatch =
        nextProjectId != null &&
        currentCluster != null &&
        currentCluster.project_id !== nextProjectId;

      if (mismatch) {
        setSelectedClusterId(undefined);
        writeClusterScope(null);
      }

      setSearchParams(
        (prev) => {
          const next = new URLSearchParams(prev);
          if (nextProjectId != null) next.set("project", String(nextProjectId));
          else next.delete("project");
          if (mismatch) next.delete("cluster");
          return next;
        },
        { replace: true },
      );
    },
    [clustersData?.clusters, selectedClusterId, setSearchParams],
  );

  const handleClusterChange = useCallback(
    (id: number | null | undefined) => {
      const cleanId = id ?? undefined;
      setSelectedClusterId(cleanId);
      writeClusterScope(cleanId ?? null);
      setSearchParams(
        (prev) => {
          const next = new URLSearchParams(prev);
          if (cleanId != null) next.set("cluster", String(cleanId));
          else next.delete("cluster");
          return next;
        },
        { replace: true },
      );
    },
    [setSearchParams],
  );

  const selectedClusterUnreachable =
    selectedClusterId != null &&
    connectivityStates[reachabilityKey("cluster", selectedClusterId)]?.state ===
      "unreachable";

  const { data: readiness } = useClusterBenchmarkReadiness(
    selectedClusterId,
    selectedClusterId != null && !selectedClusterUnreachable,
  );
  const detectedBnkVersion = readiness?.bnk_version ?? null;

  const releaseVersions = useMemo(() => {
    const fromReleases = releases
      .filter((r) => r.is_active !== false)
      .map((r) => r.bnk_manifest_version)
      .filter((v): v is string => typeof v === "string" && v.length > 0);
    const fromReadiness = readiness?.available_bnk_versions ?? [];
    return Array.from(new Set([...fromReleases, ...fromReadiness]));
  }, [releases, readiness?.available_bnk_versions]);

  const goToSetupSection = useCallback(
    (section: SetupSection) => {
      const dest =
        section === "agents"
          ? "/benchmarks/agents"
          : section === "configs"
            ? "/benchmarks/blueprints"
            : "/benchmarks/targets";
      navigate(`${dest}${buildScopeQuery(projectId, selectedClusterId)}`);
    },
    [navigate, projectId, selectedClusterId],
  );
  const goToRunsList = useCallback(
    () => navigate(`/benchmarks/runs${buildScopeQuery(projectId, selectedClusterId)}`),
    [navigate, projectId, selectedClusterId],
  );
  const goToRunDetail = useCallback(
    (runId: number) => navigate(`/benchmarks/runs/${runId}${buildScopeQuery(projectId, selectedClusterId)}`),
    [navigate, projectId, selectedClusterId],
  );
  const goToRunGroup = useCallback(
    (groupId: number) => navigate(`/benchmarks/groups/${groupId}${buildScopeQuery(projectId, selectedClusterId)}`),
    [navigate, projectId, selectedClusterId],
  );
  const goToTrends = useCallback(
    () => navigate(`/benchmarks/runs${buildScopeQuery(projectId, selectedClusterId, { view: "trends" })}`),
    [navigate, projectId, selectedClusterId],
  );
  const goToCompare = useCallback(
    (ids: number[]) => {
      if (ids.length >= 2) {
        navigate(`/benchmarks/compare${buildScopeQuery(projectId, selectedClusterId, { compare: ids.join(",") })}`);
      }
    },
    [navigate, projectId, selectedClusterId],
  );

  const launchRun = useCallback(
    (opts?: LaunchRunOptions) => {
      if (!canWrite) return;
      const cid = opts?.clusterId ?? selectedClusterId;
      navigate(
        `/benchmarks/run${buildScopeQuery(projectId, cid, {
          blueprint: opts?.blueprintKey,
          target: opts?.targetId != null ? String(opts.targetId) : undefined,
        })}`,
      );
    },
    [canWrite, navigate, projectId, selectedClusterId],
  );

  const { refresh: handleRefresh, isRefreshing } = usePageRefresh();

  const activeSectionKey = useMemo(() => {
    const p = location.pathname;
    if (p.startsWith("/benchmarks/run") && !p.startsWith("/benchmarks/runs")) {
      return "run";
    }
    if (
      p.startsWith("/benchmarks/runs") ||
      p.startsWith("/benchmarks/compare") ||
      p.startsWith("/benchmarks/groups")
    ) {
      return "runs";
    }
    if (p.startsWith("/benchmarks/targets")) return "targets";
    if (p.startsWith("/benchmarks/blueprints")) return "blueprints";
    if (p.startsWith("/benchmarks/agents")) return "agents";
    return "overview";
  }, [location.pathname]);

  const headerMeta = VIEW_HEADERS[activeSectionKey] ?? VIEW_HEADERS.overview;

  const ctxValue = useMemo<BenchmarkScopeContextValue>(
    () => ({
      projectId,
      selectedClusterId,
      bnkVersionTarget,
      detectedBnkVersion,
      onSelectCluster: handleClusterChange,
      onGoToSetup: goToSetupSection,
      onGoToRun: goToRunDetail,
      onGoToRunGroup: goToRunGroup,
      onGoToRunsList: goToRunsList,
      onGoToTrends: goToTrends,
      onGoToCompare: goToCompare,
      onLaunchRun: launchRun,
    }),
    [
      projectId,
      selectedClusterId,
      bnkVersionTarget,
      detectedBnkVersion,
      handleClusterChange,
      goToSetupSection,
      goToRunDetail,
      goToRunGroup,
      goToRunsList,
      goToTrends,
      goToCompare,
      launchRun,
    ],
  );

  return (
    <BenchmarkScopeContext.Provider value={ctxValue}>
      <div className="p-6 space-y-6">
        <div className="flex flex-wrap items-center justify-between gap-3 pb-3 border-b border-border">
          <div className="flex items-center gap-2.5 flex-wrap">
            <div>
              <div className="flex items-center gap-2">
                <h1 className="text-base font-semibold text-foreground">
                  {headerMeta.title}
                </h1>
                {selectedClusterUnreachable && (
                  <Badge
                    variant="destructive"
                    className="text-2xs gap-1"
                    data-testid="selected-cluster-unreachable-badge"
                  >
                    <AlertTriangle className="h-3 w-3" />
                    Cluster Unreachable
                  </Badge>
                )}
              </div>
              <p className="text-xs text-muted-foreground mt-0.5">
                {headerMeta.subtitle}
              </p>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <ClusterPicker
              value={selectedClusterId ?? null}
              onChange={handleClusterChange}
              showProjectSelector
              projectId={projectId}
              onProjectChange={handleProjectChange}
            />
            {(activeSectionKey === "blueprints" ||
              activeSectionKey === "targets") && (
              <BnkVersionTargetSelect
                value={bnkVersionTarget}
                onChange={setBnkVersionTarget}
                detectedVersion={detectedBnkVersion}
                releaseVersions={releaseVersions}
              />
            )}
            <Button
              variant="outline"
              size="sm"
              className="h-8 gap-1.5 text-xs"
              onClick={handleRefresh}
              disabled={isRefreshing}
            >
              <RefreshCw
                className={`h-3.5 w-3.5 ${isRefreshing ? "animate-spin" : ""}`}
              />
              Refresh
            </Button>
            {canWrite && activeSectionKey !== "run" && (
              <Button
                variant="default"
                size="sm"
                className="h-8 gap-1.5 text-xs"
                disabled={selectedClusterUnreachable}
                onClick={() => launchRun()}
                data-testid="new-benchmark-run-cta"
              >
                <Play className="h-3.5 w-3.5" />
                New Benchmark Run
              </Button>
            )}
          </div>
        </div>

        <Outlet />
      </div>
    </BenchmarkScopeContext.Provider>
  );
}
