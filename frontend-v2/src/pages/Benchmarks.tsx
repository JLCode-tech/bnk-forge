/**
 * Benchmarks page — Overview & Fleet Readiness / Runs / Target Setup & Blueprints.
 *
 * Enforces All Projects + All Clusters parity (live reachability badges + clearing
 * out-of-project cluster selection) and gates all mutating CTAs behind useRole().
 */
import { lazy, Suspense, useCallback, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { usePageRefresh } from "@/hooks/usePageRefresh";
// eslint-disable-next-line no-restricted-imports -- Vertical flush sub-sidebar requires Radix TabsList + TabsTrigger
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { ResourceViewTabs } from "@/components/layout/ResourceViewTabs";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Zap,
  GitCompare,
  Settings2,
  Activity,
  Server,
  LayoutDashboard,
  ArrowLeft,
  SearchX,
  LineChart,
  RefreshCw,
  Play,
  AlertTriangle,
} from "lucide-react";

import {
  BenchmarkOverviewTab,
  type WizardPresetOptions,
} from "./BenchmarkOverviewTab";
import type { RunBenchmarkWizardLaunchResult } from "./RunBenchmarkWizard";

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
const RunBenchmarkWizard = lazy(() =>
  import("./RunBenchmarkWizard").then((m) => ({
    default: m.RunBenchmarkWizard,
  })),
);
import {
  deriveRunsViewState,
  derivePrimaryTabState,
  type SetupSection,
} from "./benchmark-runs-view";
import { ClusterPicker } from "@/components/observability/pickers";
import { CollapsibleInnerSidebar } from "@/components/layout/InnerSidebar";
import { readClusterScope, writeClusterScope } from "@/hooks/useClusterScope";
import { useBenchmarkSummary } from "@/hooks/useBenchmarks";
import { useConnectivity } from "@/hooks/useConnectivity";
import { reachabilityKey } from "@/lib/api/connectivity";
import { useRole } from "@/hooks/useRole";
import { STORAGE_KEYS } from "@/lib/storage-keys";

function readInitialProjectScope(param: string | null): number | null {
  if (param === "all") return null;
  if (param) {
    const parsed = Number(param);
    return Number.isFinite(parsed) && parsed > 0 ? parsed : null;
  }
  try {
    const stored = localStorage.getItem(STORAGE_KEYS.PROJECT_SCOPE);
    if (!stored || stored === "all") return null;
    const parsed = parseInt(stored, 10);
    return Number.isFinite(parsed) && parsed > 0 ? parsed : null;
  } catch {
    return null;
  }
}

function BenchmarkSetupSection({
  activeSection,
  onSectionChange,
  selectedClusterId,
  projectId,
  onRunBlueprint,
}: {
  activeSection: SetupSection;
  onSectionChange: (section: SetupSection) => void;
  selectedClusterId?: number;
  projectId?: number | null;
  onRunBlueprint?: (blueprintKey: string) => void;
}) {
  return (
    <Tabs
      value={activeSection}
      onValueChange={(v) => onSectionChange(v as SetupSection)}
    >
      <ResourceViewTabs
        variant="inline"
        aria-label="Setup sections"
        active={activeSection}
        onChange={(key) => onSectionChange(key as SetupSection)}
        tabs={[
          { key: "targets", label: "Targets", icon: Zap },
          { key: "agents", label: "Agents", icon: Server },
          { key: "configs", label: "Blueprints & Configs", icon: Settings2 },
        ]}
      />
      <TabsContent value="targets" className="mt-6">
        <BenchmarkTargetsTab
          selectedClusterId={selectedClusterId}
          projectId={projectId}
        />
      </TabsContent>
      <TabsContent value="agents" className="mt-6">
        <BenchmarkAgentsTab
          selectedClusterId={selectedClusterId}
          projectId={projectId}
        />
      </TabsContent>
      <TabsContent value="configs" className="mt-6">
        <BenchmarkConfigsTab
          selectedClusterId={selectedClusterId}
          projectId={projectId}
          onRunBlueprint={onRunBlueprint}
        />
      </TabsContent>
    </Tabs>
  );
}

function BenchmarkRunsSection({
  searchParams,
  setSearchParams,
  selectedClusterId,
  projectId,
}: {
  searchParams: URLSearchParams;
  setSearchParams: (params: URLSearchParams) => void;
  selectedClusterId?: number;
  projectId?: number | null;
}) {
  const [proxyFilter, setProxyFilter] = useState("");
  const [statusFilter, setStatusFilter] = useState("");
  const [searchQuery, setSearchQuery] = useState("");
  const [pendingCompareIds, setPendingCompareIds] = useState<number[]>([]);

  const {
    subView,
    selectedRunId,
    compareRunIds,
    selectedGroupId,
    curveGroupIds,
  } = deriveRunsViewState(searchParams);

  const goToList = useCallback(() => {
    const next = new URLSearchParams(searchParams);
    next.delete("run");
    next.delete("group");
    next.delete("compare");
    next.delete("view");
    next.set("tab", "runs");
    setSearchParams(next);
  }, [searchParams, setSearchParams]);

  const goToDetail = useCallback(
    (id: number) => {
      const next = new URLSearchParams(searchParams);
      next.delete("group");
      next.delete("compare");
      next.delete("view");
      next.set("tab", "runs");
      next.set("run", String(id));
      setSearchParams(next);
    },
    [searchParams, setSearchParams],
  );

  const goToCompare = useCallback(
    (ids: number[]) => {
      if (ids.length < 2) return;
      const next = new URLSearchParams(searchParams);
      next.delete("run");
      next.delete("group");
      next.delete("view");
      next.set("tab", "runs");
      next.set("compare", ids.join(","));
      setSearchParams(next);
    },
    [searchParams, setSearchParams],
  );

  const goToTrends = useCallback(() => {
    const next = new URLSearchParams(searchParams);
    next.delete("run");
    next.delete("group");
    next.delete("compare");
    next.set("tab", "runs");
    next.set("view", "trends");
    setSearchParams(next);
  }, [searchParams, setSearchParams]);

  const goToCurves = useCallback(
    (ids: number[]) => {
      const next = new URLSearchParams(searchParams);
      next.delete("run");
      next.delete("group");
      next.delete("compare");
      next.set("tab", "runs");
      next.set("view", "curves");
      if (ids.length) next.set("groups", ids.join(","));
      else next.delete("groups");
      setSearchParams(next);
    },
    [searchParams, setSearchParams],
  );

  const toggleCompare = useCallback((id: number) => {
    setPendingCompareIds((prev) =>
      prev.includes(id) ? prev.filter((r) => r !== id) : [...prev, id],
    );
  }, []);

  if (subView === "detail") {
    if (selectedRunId == null) {
      return (
        <EmptyState
          icon={SearchX}
          title="Invalid run id"
          description="The run id in the URL isn't valid."
          action={{
            label: "Back to runs",
            onClick: goToList,
            variant: "outline",
          }}
        />
      );
    }
    return (
      <BenchmarkRunDetail
        runId={selectedRunId}
        onBack={goToList}
        onCompare={goToCompare}
      />
    );
  }

  if (subView === "group") {
    if (selectedGroupId == null) {
      return (
        <EmptyState
          icon={SearchX}
          title="Invalid run-group id"
          description="The run-group id in the URL isn't valid."
          action={{
            label: "Back to runs",
            onClick: goToList,
            variant: "outline",
          }}
        />
      );
    }
    return (
      <div className="space-y-4">
        <Button
          variant="ghost"
          size="sm"
          className="gap-1.5"
          onClick={goToList}
        >
          <ArrowLeft className="h-3.5 w-3.5" />
          Back to runs
        </Button>
        <div className="flex justify-end">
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
    );
  }

  if (subView === "compare") {
    return (
      <div className="space-y-4">
        <Button
          variant="ghost"
          size="sm"
          className="gap-1.5"
          onClick={goToList}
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
              onClick: goToList,
              variant: "outline",
            }}
          />
        )}
      </div>
    );
  }

  if (subView === "curves") {
    return (
      <div className="space-y-4">
        <Button
          variant="ghost"
          size="sm"
          className="gap-1.5"
          onClick={goToList}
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
    );
  }

  if (subView === "trends") {
    return (
      <div className="space-y-4">
        <Button
          variant="ghost"
          size="sm"
          className="gap-1.5"
          onClick={goToList}
        >
          <ArrowLeft className="h-3.5 w-3.5" />
          Back to runs
        </Button>
        <BenchmarkTrendsView
          selectedClusterId={selectedClusterId}
          projectId={projectId}
        />
      </div>
    );
  }

  return (
    <BenchmarkRunsTab
      proxyFilter={proxyFilter}
      onProxyFilterChange={setProxyFilter}
      statusFilter={statusFilter}
      onStatusFilterChange={setStatusFilter}
      searchQuery={searchQuery}
      onSearchChange={setSearchQuery}
      onSelectRun={goToDetail}
      compareRunIds={pendingCompareIds}
      onToggleCompare={toggleCompare}
      onCompare={() => goToCompare(pendingCompareIds)}
      onViewTrends={goToTrends}
      onViewCurves={() => goToCurves([])}
      selectedClusterId={selectedClusterId}
      projectId={projectId}
    />
  );
}

export default function Benchmarks() {
  const { isOperator: canWrite } = useRole();
  const { states: connectivityStates } = useConnectivity();
  const [searchParams, setSearchParams] = useSearchParams();
  const [wizardOpen, setWizardOpen] = useState(false);
  const [wizardPreset, setWizardPreset] = useState<WizardPresetOptions>({});

  const projectParam = searchParams.get("project");
  const [projectId, setProjectId] = useState<number | null>(() =>
    readInitialProjectScope(projectParam),
  );

  const clusterParam = searchParams.get("cluster");
  const selectedClusterId =
    clusterParam === "all"
      ? undefined
      : clusterParam
        ? Number(clusterParam)
        : (readClusterScope() ?? undefined);

  const selectedClusterUnreachable =
    selectedClusterId != null &&
    connectivityStates[reachabilityKey("cluster", selectedClusterId)]?.state ===
      "unreachable";

  const handleProjectChange = useCallback(
    (nextProjectId: number | null) => {
      setProjectId(nextProjectId);
      const next = new URLSearchParams(searchParams);
      if (nextProjectId != null) {
        next.set("project", String(nextProjectId));
      } else {
        next.delete("project");
      }
      setSearchParams(next);
    },
    [searchParams, setSearchParams],
  );

  const handleClusterChange = useCallback(
    (id: number | null | undefined) => {
      writeClusterScope(id ?? null);
      const next = new URLSearchParams(searchParams);
      if (id != null) {
        next.set("cluster", String(id));
      } else {
        next.set("cluster", "all");
      }
      setSearchParams(next);
    },
    [searchParams, setSearchParams],
  );

  const { primaryTab, setupSection } = derivePrimaryTabState(searchParams);

  const goToPrimaryTab = useCallback(
    (tab: string) => {
      const next = new URLSearchParams(searchParams);
      next.delete("run");
      next.delete("group");
      next.delete("compare");
      next.delete("view");
      if (tab === "runs") {
        next.set("tab", "runs");
      } else if (tab === "setup") {
        next.set("tab", "setup");
        next.set("section", setupSection);
      } else {
        next.set("tab", "overview");
      }
      setSearchParams(next);
    },
    [searchParams, setSearchParams, setupSection],
  );

  const goToSetupSection = useCallback(
    (section: SetupSection) => {
      const next = new URLSearchParams(searchParams);
      next.delete("run");
      next.delete("group");
      next.delete("compare");
      next.delete("view");
      next.set("tab", "setup");
      next.set("section", section);
      setSearchParams(next);
    },
    [searchParams, setSearchParams],
  );

  const goToRunDetail = useCallback(
    (runId: number) => {
      const next = new URLSearchParams(searchParams);
      next.delete("group");
      next.delete("compare");
      next.delete("view");
      next.set("tab", "runs");
      next.set("run", String(runId));
      setSearchParams(next);
    },
    [searchParams, setSearchParams],
  );

  const goToRunGroup = useCallback(
    (groupId: number) => {
      const next = new URLSearchParams(searchParams);
      next.delete("run");
      next.delete("compare");
      next.delete("view");
      next.set("tab", "runs");
      next.set("group", String(groupId));
      setSearchParams(next);
    },
    [searchParams, setSearchParams],
  );

  const goToTrends = useCallback(() => {
    const next = new URLSearchParams(searchParams);
    next.delete("run");
    next.delete("group");
    next.delete("compare");
    next.set("tab", "runs");
    next.set("view", "trends");
    setSearchParams(next);
  }, [searchParams, setSearchParams]);

  const goToCompare = useCallback(
    (ids: number[]) => {
      if (ids.length < 2) return;
      const next = new URLSearchParams(searchParams);
      next.delete("run");
      next.delete("group");
      next.delete("view");
      next.set("tab", "runs");
      next.set("compare", ids.join(","));
      setSearchParams(next);
    },
    [searchParams, setSearchParams],
  );

  const openWizard = useCallback(
    (reRunOrPreset: boolean | WizardPresetOptions = false) => {
      if (!canWrite) return;
      if (typeof reRunOrPreset === "boolean") {
        setWizardPreset({
          reRunLast: reRunOrPreset,
          clusterId: selectedClusterId,
        });
      } else {
        setWizardPreset({
          clusterId: reRunOrPreset.clusterId ?? selectedClusterId,
          blueprintKey: reRunOrPreset.blueprintKey,
          reRunLast: reRunOrPreset.reRunLast,
        });
      }
      setWizardOpen(true);
    },
    [canWrite, selectedClusterId],
  );

  const handleWizardLaunched = useCallback(
    (result: RunBenchmarkWizardLaunchResult) => {
      if (result.compareRunIds && result.compareRunIds.length >= 2) {
        goToCompare(result.compareRunIds);
      } else if (result.runId != null) {
        goToRunDetail(result.runId);
      } else if (result.groupId != null) {
        goToRunGroup(result.groupId);
      }
    },
    [goToCompare, goToRunDetail, goToRunGroup],
  );

  const { refresh: handleRefresh, isRefreshing } = usePageRefresh();
  const { data: summaryData } = useBenchmarkSummary(
    selectedClusterId,
    projectId ?? undefined,
  );
  const totalRuns = summaryData?.total_runs ?? 0;

  const activeViewMeta =
    primaryTab === "runs"
      ? {
          title: "Benchmark Runs",
          subtitle:
            "Inspect individual runs, compare F5EPP vs baseline routing, and analyze latency curves.",
        }
      : primaryTab === "setup"
        ? {
            title: "Target Setup, Agents & Blueprints",
            subtitle:
              "Manage LLM targets, zero-SSH in-cluster agents, and portable benchmark blueprints.",
          }
        : {
            title: "Overview & Fleet Readiness",
            subtitle:
              "Multi-cluster BNK 2.4.3 F5EPP readiness and live LLM inference telemetry.",
          };

  return (
    <>
      <Tabs
        value={primaryTab}
        onValueChange={goToPrimaryTab}
        orientation="vertical"
        className="flex min-h-[calc(100vh-3rem)]"
      >
        {/* Left Flush Inner Sub-Sidebar */}
        <CollapsibleInnerSidebar className="w-52 shrink-0 border-r border-border bg-card/30 p-3 space-y-4">
          <div className="px-2 pt-1 pb-2 border-b border-border">
            <h1 className="text-sm font-semibold text-foreground">
              Benchmarks
            </h1>
            <p className="text-[11px] text-muted-foreground mt-0.5 leading-relaxed">
              BNK 2.4.3 F5EPP, AIGateway &amp; LLM routing benchmarks
            </p>
          </div>

          <div className="space-y-1">
            <div className="px-2.5 py-1 text-2xs font-semibold uppercase tracking-wider text-muted-foreground">
              BENCHMARK VIEWS
            </div>
            <TabsList
              aria-label="Benchmark sections"
              className="flex flex-col items-stretch h-auto bg-transparent p-0 gap-0.5"
            >
              <TabsTrigger
                value="overview"
                className="w-full justify-start gap-2 px-2.5 py-1.5 text-xs font-medium data-[state=active]:bg-primary/10 data-[state=active]:text-primary data-[state=active]:shadow-none"
              >
                <LayoutDashboard className="h-3.5 w-3.5 shrink-0" />
                <span className="truncate">Overview &amp; Fleet</span>
              </TabsTrigger>
              <TabsTrigger
                value="runs"
                className="w-full justify-between gap-2 px-2.5 py-1.5 text-xs font-medium data-[state=active]:bg-primary/10 data-[state=active]:text-primary data-[state=active]:shadow-none"
              >
                <span className="flex items-center gap-2 min-w-0">
                  <Activity className="h-3.5 w-3.5 shrink-0" />
                  <span className="truncate">Benchmark Runs</span>
                </span>
                <Badge
                  variant="secondary"
                  className="text-2xs px-1.5 py-0 h-4 tabular-nums"
                >
                  {totalRuns}
                </Badge>
              </TabsTrigger>
              <TabsTrigger
                value="setup"
                className="w-full justify-start gap-2 px-2.5 py-1.5 text-xs font-medium data-[state=active]:bg-primary/10 data-[state=active]:text-primary data-[state=active]:shadow-none"
              >
                <Settings2 className="h-3.5 w-3.5 shrink-0" />
                <span className="truncate">Setup &amp; Blueprints</span>
              </TabsTrigger>
            </TabsList>
          </div>
        </CollapsibleInnerSidebar>

        {/* Right Content Pane */}
        <div className="flex-1 min-w-0 p-6 space-y-6 overflow-y-auto">
          <div className="flex flex-wrap items-center justify-between gap-3 pb-3 border-b border-border">
            <div className="flex items-center gap-2.5 flex-wrap">
              <div>
                <div className="flex items-center gap-2">
                  <h2 className="text-base font-semibold text-foreground">
                    {activeViewMeta.title}
                  </h2>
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
                  {activeViewMeta.subtitle}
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
              {canWrite && (
                <Button
                  variant="default"
                  size="sm"
                  className="h-8 gap-1.5 text-xs"
                  disabled={selectedClusterUnreachable}
                  onClick={() => openWizard(false)}
                >
                  <Play className="h-3.5 w-3.5" />
                  Run Benchmark
                </Button>
              )}
            </div>
          </div>

          <TabsContent value="overview" className="mt-0">
            <BenchmarkOverviewTab
              onGoToSetup={goToSetupSection}
              onGoToRun={goToRunDetail}
              onGoToRunsList={() => goToPrimaryTab("runs")}
              onGoToTrends={goToTrends}
              onGoToCompare={goToCompare}
              onOpenWizard={openWizard}
              selectedClusterId={selectedClusterId}
              projectId={projectId}
              onSelectCluster={handleClusterChange}
            />
          </TabsContent>
          <TabsContent value="runs" className="mt-0">
            <Suspense fallback={<Skeleton className="h-64 w-full" />}>
              <BenchmarkRunsSection
                searchParams={searchParams}
                setSearchParams={setSearchParams}
                selectedClusterId={selectedClusterId}
                projectId={projectId}
              />
            </Suspense>
          </TabsContent>
          <TabsContent value="setup" className="mt-0">
            <Suspense fallback={<Skeleton className="h-64 w-full" />}>
              <BenchmarkSetupSection
                activeSection={setupSection}
                onSectionChange={goToSetupSection}
                selectedClusterId={selectedClusterId}
                projectId={projectId}
                onRunBlueprint={(bpKey) => openWizard({ blueprintKey: bpKey })}
              />
            </Suspense>
          </TabsContent>
        </div>
      </Tabs>

      {canWrite && wizardOpen && (
        <Suspense fallback={null}>
          <RunBenchmarkWizard
            open={wizardOpen}
            onOpenChange={setWizardOpen}
            onLaunched={handleWizardLaunched}
            onGoToSetup={goToSetupSection}
            initialReRunLast={wizardPreset.reRunLast}
            initialClusterId={wizardPreset.clusterId}
            initialBlueprintKey={wizardPreset.blueprintKey}
            projectId={projectId}
          />
        </Suspense>
      )}
    </>
  );
}
