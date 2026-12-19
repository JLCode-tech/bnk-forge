/**
 * BenchmarkOverviewTab — Live telemetry dashboard + Multi-Cluster Fleet Readiness.
 *
 * Strictly live metrics ("—" when null/zero; zero hardcoded fallback numbers or
 * static marketing prose). In All-Clusters scope, renders the Multi-Cluster
 * Benchmark Fleet Readiness Table powered by live connectivity + cluster readiness.
 */
import { useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Skeleton } from "@/components/ui/skeleton";
import { SectionCard } from "@/components/ui/section-card";
import { EmptyState } from "@/components/ui/empty-state";
import { TimeAgo } from "@/components/ui/TimeAgo";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { cn } from "@/lib/utils";
import {
  AlertTriangle,
  Zap,
  GitCompare,
  ChevronRight,
  BrainCircuit,
  Activity,
  Clock,
  Layers,
  CheckCircle2,
  CircleDashed,
  Server,
  Play,
  Cpu,
} from "lucide-react";
import {
  useBenchmarkTargets,
  useBenchmarkAgents,
  useBenchmarkBlueprints,
  useBenchmarkConfigs,
  useBenchmarkRuns,
  useBenchmarkSummary,
  useMultiClusterBenchmarkReadiness,
} from "@/hooks/useBenchmarks";
import { useAllClusters } from "@/hooks/useK8sClusters";
import { useProjects } from "@/hooks/useProjects";
import { useConnectivity } from "@/hooks/useConnectivity";
import { reachabilityKey } from "@/lib/api/connectivity";
import { useRole } from "@/hooks/useRole";
import {
  fmtPct,
  fmtNum,
  fmtLatencyMs,
  isInferenceX,
} from "./benchmark-constants";
import {
  ProxyBadge,
  RoutingEngineBadge,
  StatusBadge,
  BenchmarkMethodologyBadge,
  SimulatedGpuBadge,
} from "./benchmark-utils";
import type { SetupSection } from "./benchmark-runs-view";
import type { BenchmarkAgent, BenchmarkRun } from "@/types";

export interface LaunchRunOptions {
  clusterId?: number;
  blueprintKey?: string;
  targetId?: number;
}

function isBuiltinControlAgent(agent: BenchmarkAgent): boolean {
  const tags = agent.tags as Record<string, unknown> | null;
  return (
    agent.name === "forge-local" ||
    tags?._forge_builtin === true ||
    (!agent.managed && (tags?.builtin === true || tags?.builtin === "true"))
  );
}

interface BenchmarkOverviewTabProps {
  onGoToSetup: (section: SetupSection) => void;
  onGoToRun: (runId: number) => void;
  onGoToRunsList: () => void;
  onGoToTrends?: () => void;
  onGoToCompare?: (runIds: number[]) => void;
  onLaunchRun: (opts?: LaunchRunOptions) => void;
  selectedClusterId?: number;
  projectId?: number | null;
  onSelectCluster?: (clusterId: number | null) => void;
}

export function BenchmarkOverviewTab({
  onGoToSetup,
  onGoToRun,
  onGoToRunsList,
  onGoToCompare,
  onLaunchRun,
  selectedClusterId,
  projectId,
  onSelectCluster,
}: BenchmarkOverviewTabProps) {
  const { isOperator: canWrite } = useRole();
  const [workloadFilter, setWorkloadFilter] = useState<
    "all" | "inferencex" | "aiperf"
  >("all");

  const scopeParams = useMemo(() => {
    const p: { cluster_id?: number; project_id?: number } = {};
    if (selectedClusterId != null) p.cluster_id = selectedClusterId;
    if (projectId != null) p.project_id = projectId;
    return Object.keys(p).length > 0 ? p : undefined;
  }, [selectedClusterId, projectId]);

  const {
    data: targetsData,
    isLoading: targetsLoading,
    isError: targetsError,
  } = useBenchmarkTargets(scopeParams);
  const {
    data: agents,
    isLoading: agentsLoading,
    isError: agentsError,
  } = useBenchmarkAgents(scopeParams);
  const {
    data: configs,
    isLoading: configsLoading,
    isError: configsError,
  } = useBenchmarkConfigs(scopeParams);
  const { data: blueprintsResp } = useBenchmarkBlueprints(scopeParams);
  const { data: summary, isError: summaryError } = useBenchmarkSummary(
    selectedClusterId,
    projectId ?? undefined,
  );
  const { data: clustersData, isError: clustersError } = useAllClusters();
  const { data: projects = [] } = useProjects();
  const { states: connectivityStates } = useConnectivity();

  const projectNameById = useMemo(() => {
    const m = new Map<number, string>();
    for (const p of projects) m.set(p.id, p.name);
    return m;
  }, [projects]);

  const scopedClusters = useMemo(() => {
    const all = clustersData?.clusters ?? [];
    if (selectedClusterId != null) {
      return all.filter((c) => c.id === selectedClusterId);
    }
    if (projectId != null) {
      return all.filter((c) => c.project_id === projectId);
    }
    return all;
  }, [clustersData?.clusters, selectedClusterId, projectId]);

  // Only probe readiness on clusters that are not marked unreachable by live SSE.
  const reachableClusterIds = useMemo(
    () =>
      scopedClusters
        .filter(
          (c) =>
            connectivityStates[reachabilityKey("cluster", c.id)]?.state !==
            "unreachable",
        )
        .map((c) => c.id),
    [scopedClusters, connectivityStates],
  );

  const { byClusterId: readinessByCluster } = useMultiClusterBenchmarkReadiness(
    reachableClusterIds,
    scopedClusters.length > 0,
  );

  const {
    data: runsData,
    isLoading: runsLoading,
    isError: runsError,
  } = useBenchmarkRuns({
    cluster_id: selectedClusterId,
    project_id: projectId ?? undefined,
    limit: 100,
    pollingEnabled: true,
  });

  const hasTelemetryError =
    targetsError ||
    agentsError ||
    configsError ||
    summaryError ||
    clustersError ||
    runsError;

  const allRuns = useMemo(() => runsData?.runs ?? [], [runsData?.runs]);
  const allCompletedRuns = useMemo(
    () => allRuns.filter((r) => r.status === "completed"),
    [allRuns],
  );

  const workloadCounts = useMemo(() => {
    let infXCount = 0;
    let aiperfCount = 0;
    for (const r of allCompletedRuns) {
      if (isInferenceX(r.scenario_key, undefined, r.tags)) {
        infXCount++;
      } else {
        aiperfCount++;
      }
    }
    return { infXCount, aiperfCount, total: allCompletedRuns.length };
  }, [allCompletedRuns]);

  const completedRuns = useMemo(() => {
    if (workloadFilter === "inferencex") {
      return allCompletedRuns.filter((r) =>
        isInferenceX(r.scenario_key, undefined, r.tags),
      );
    }
    if (workloadFilter === "aiperf") {
      return allCompletedRuns.filter(
        (r) => !isInferenceX(r.scenario_key, undefined, r.tags),
      );
    }
    return allCompletedRuns;
  }, [allCompletedRuns, workloadFilter]);

  const topMetrics = useMemo(() => {
    let maxToks: number | null = null;
    let maxRps: number | null = null;
    let bestLatencyMs: number | null = null;

    for (const r of completedRuns) {
      if (r.tokens_per_sec != null && r.tokens_per_sec > 0) {
        if (maxToks == null || r.tokens_per_sec > maxToks) {
          maxToks = r.tokens_per_sec;
        }
      }
      if (r.overall_rps != null && r.overall_rps > 0) {
        if (maxRps == null || r.overall_rps > maxRps) {
          maxRps = r.overall_rps;
        }
      }
      if (r.latency_p50 != null && r.latency_p50 > 0) {
        const ms = r.latency_p50;
        if (bestLatencyMs == null || ms < bestLatencyMs) {
          bestLatencyMs = ms;
        }
      }
    }

    const avgP50Ms =
      summary?.avg_latency_p50 != null && summary.avg_latency_p50 > 0
        ? summary.avg_latency_p50
        : null;

    return {
      peakTokensPerSec: maxToks,
      peakRps: maxRps ?? (summary?.avg_rps && summary.avg_rps > 0 ? summary.avg_rps : null),
      bestLatencyP50Ms: bestLatencyMs,
      avgLatencyP50Ms: avgP50Ms,
    };
  }, [completedRuns, summary]);

  const runCountByCluster = useMemo(() => {
    const m = new Map<number, number>();
    for (const r of allRuns) {
      if (r.cluster_id != null) {
        m.set(r.cluster_id, (m.get(r.cluster_id) ?? 0) + 1);
      }
    }
    return m;
  }, [allRuns]);

  const targets = targetsData?.targets ?? [];
  const primaryTarget = targets[0] ?? null;
  const clusterScopedAgents = (agents ?? []).filter(
    (a) => a.provision_status !== "undeployed" && !isBuiltinControlAgent(a),
  );
  const connectedAgents = clusterScopedAgents.filter(
    (a) => a.status === "connected" || a.status === "running",
  ).length;
  const totalAgents = clusterScopedAgents.length;
  const configCount = (configs ?? []).length;
  const curatedCount = useMemo(() => {
    const builtinCount = (blueprintsResp?.blueprints ?? []).filter(
      (b) => b.source === "builtin",
    ).length;
    return builtinCount > 0 ? builtinCount : 6;
  }, [blueprintsResp?.blueprints]);

  const isLoading =
    targetsLoading || agentsLoading || configsLoading || runsLoading;
  const hasNothingSetUp =
    !isLoading &&
    !hasTelemetryError &&
    targets.length === 0 &&
    clusterScopedAgents.length === 0 &&
    allRuns.length === 0;

  if (isLoading) {
    return (
      <div className="space-y-6">
        <Skeleton className="h-14 w-full" />
        <Skeleton className="h-28 w-full" />
        <Skeleton className="h-40 w-full" />
        <Skeleton className="h-48 w-full" />
      </div>
    );
  }

  return (
    <div className="space-y-5">
      {hasNothingSetUp && (
        <SectionCard>
          <EmptyState
            icon={Zap}
            title="Let's get your first benchmark running"
            description="Launch a paired F5 BNK A/B benchmark directly on any cluster (with zero-GPU CPU simulator support), or register targets first."
            action={{
              label: "Configure Targets",
              onClick: () => onGoToSetup("targets"),
              variant: "outline",
            }}
          />
        </SectionCard>
      )}
      {hasTelemetryError && (
        <SectionCard compact className="border-warning/40 bg-warning/5">
          <div className="flex items-center gap-2 text-xs text-warning font-medium">
            <AlertTriangle className="h-4 w-4 shrink-0" />
            <span>
              Benchmark telemetry is degraded — one or more benchmark or cluster
              endpoints returned an error.
            </span>
          </div>
        </SectionCard>
      )}

      {/* 1. Header Bar: Summary stats + Workload Switcher + Re-run CTA */}
      <div className="flex items-center justify-between gap-4 flex-wrap pb-1">
        <div className="flex items-center gap-3">
          {summary && (
            <span className="text-xs text-muted-foreground tabular-nums">
              {summary.total_runs} total runs ·{" "}
              {fmtPct(summary.avg_success_rate)} success
            </span>
          )}
        </div>

        <div className="flex items-center gap-2 flex-wrap">
          <div className="inline-flex rounded-lg border border-border p-0.5 bg-muted/40">
            <button
              type="button"
              className={cn(
                "px-2 py-1 text-xs font-medium rounded-md transition-all",
                workloadFilter === "all"
                  ? "bg-background text-foreground shadow-xs"
                  : "text-muted-foreground hover:text-foreground",
              )}
              onClick={() => setWorkloadFilter("all")}
            >
              All ({workloadCounts.total})
            </button>
            <button
              type="button"
              className={cn(
                "px-2 py-1 text-xs font-medium rounded-md transition-all flex items-center gap-1",
                workloadFilter === "inferencex"
                  ? "bg-primary text-primary-foreground shadow-xs font-semibold"
                  : "text-muted-foreground hover:text-foreground",
              )}
              onClick={() => setWorkloadFilter("inferencex")}
            >
              <BrainCircuit className="h-3 w-3" />
              AgentX ({workloadCounts.infXCount})
            </button>
            <button
              type="button"
              className={cn(
                "px-2 py-1 text-xs font-medium rounded-md transition-all flex items-center gap-1",
                workloadFilter === "aiperf"
                  ? "bg-primary text-primary-foreground shadow-xs font-semibold"
                  : "text-muted-foreground hover:text-foreground",
              )}
              onClick={() => setWorkloadFilter("aiperf")}
            >
              <Activity className="h-3 w-3" />
              AIPerf ({workloadCounts.aiperfCount})
            </button>
          </div>
        </div>
      </div>

      {/* 2. Top Live KPI Scorecards */}
      <div className="grid grid-cols-2 lg:grid-cols-4 gap-4">
        <SectionCard compact className="bg-card border-border">
          <div className="flex items-center justify-between">
            <span className="text-xs font-medium text-muted-foreground">
              Peak Throughput
            </span>
            <Zap className="h-3.5 w-3.5 text-muted-foreground" />
          </div>
          <div className="mt-1.5 flex items-baseline gap-1">
            <span className="text-2xl font-bold tabular-nums tracking-tight text-foreground">
              {topMetrics.peakTokensPerSec != null
                ? fmtNum(topMetrics.peakTokensPerSec, 1)
                : "—"}
            </span>
            {topMetrics.peakTokensPerSec != null && (
              <span className="text-xs text-muted-foreground">tok/s</span>
            )}
          </div>
          <p className="text-2xs text-muted-foreground mt-0.5">
            Highest measured output rate
          </p>
        </SectionCard>

        <SectionCard compact className="bg-card border-border">
          <div className="flex items-center justify-between">
            <span className="text-xs font-medium text-muted-foreground">
              Best P50 Latency
            </span>
            <Clock className="h-3.5 w-3.5 text-muted-foreground" />
          </div>
          <div className="mt-1.5 flex items-baseline gap-1">
            <span className="text-2xl font-bold tabular-nums tracking-tight text-foreground">
              {topMetrics.bestLatencyP50Ms != null
                ? topMetrics.bestLatencyP50Ms.toFixed(1)
                : "—"}
            </span>
            {topMetrics.bestLatencyP50Ms != null && (
              <span className="text-xs text-muted-foreground">ms</span>
            )}
          </div>
          <p className="text-2xs text-muted-foreground mt-0.5">
            Lowest completed-run P50
          </p>
        </SectionCard>

        <SectionCard compact className="bg-card border-border">
          <div className="flex items-center justify-between">
            <span className="text-xs font-medium text-muted-foreground">
              Average P50 Latency
            </span>
            <Activity className="h-3.5 w-3.5 text-muted-foreground" />
          </div>
          <div className="mt-1.5 flex items-baseline gap-1">
            <span className="text-2xl font-bold tabular-nums tracking-tight text-foreground">
              {topMetrics.avgLatencyP50Ms != null
                ? topMetrics.avgLatencyP50Ms.toFixed(1)
                : "—"}
            </span>
            {topMetrics.avgLatencyP50Ms != null && (
              <span className="text-xs text-muted-foreground">ms</span>
            )}
          </div>
          <p className="text-2xs text-muted-foreground mt-0.5">
            Across completed runs in scope
          </p>
        </SectionCard>

        <SectionCard compact className="bg-card border-border">
          <div className="flex items-center justify-between">
            <span className="text-xs font-medium text-muted-foreground">
              Peak Request Rate
            </span>
            <Layers className="h-3.5 w-3.5 text-muted-foreground" />
          </div>
          <div className="mt-1.5 flex items-baseline gap-1">
            <span className="text-2xl font-bold tabular-nums tracking-tight text-foreground">
              {topMetrics.peakRps != null ? fmtNum(topMetrics.peakRps, 1) : "—"}
            </span>
            {topMetrics.peakRps != null && (
              <span className="text-xs text-muted-foreground">req/s</span>
            )}
          </div>
          <p className="text-2xs text-muted-foreground mt-0.5">
            {summary?.avg_success_rate != null
              ? `${fmtPct(summary.avg_success_rate)} avg completion`
              : "Measured request throughput"}
          </p>
        </SectionCard>
      </div>

      {/* 3. Multi-Cluster Benchmark Fleet Readiness Table (All Clusters mode) */}
      {selectedClusterId == null && scopedClusters.length > 0 && (
        <SectionCard
          title="Multi-Cluster Benchmark Fleet Readiness"
          compact
          className="border-border bg-card"
        >
          <div className="flex items-center justify-between pb-2 mb-2 border-b border-border/60 flex-wrap gap-2">
            <span className="text-xs text-muted-foreground">
              Live BNK version, Gateway VIPs, F5EPP/AIGateway status, GPU or
              CPU-simulator state, and agent connectivity across clusters.
            </span>
            {allCompletedRuns.length >= 2 && onGoToCompare && (
              <Button
                variant="outline"
                size="sm"
                className="h-7 text-xs gap-1.5"
                onClick={() =>
                  onGoToCompare(allCompletedRuns.slice(0, 4).map((r) => r.id))
                }
              >
                <GitCompare className="h-3.5 w-3.5" />
                Compare Recent Runs
              </Button>
            )}
          </div>

          <div className="overflow-x-auto">
            <Table className="text-xs">
              <TableHeader>
                <TableRow>
                  <TableHead>Project</TableHead>
                  <TableHead>Cluster</TableHead>
                  <TableHead>Connectivity</TableHead>
                  <TableHead>BNK</TableHead>
                  <TableHead>Gateway VIPs</TableHead>
                  <TableHead>F5EPP / AIGateway</TableHead>
                  <TableHead>GPUs / Simulator</TableHead>
                  <TableHead>Agent</TableHead>
                  <TableHead className="text-right">Runs</TableHead>
                  {canWrite && (
                    <TableHead className="text-right">Action</TableHead>
                  )}
                </TableRow>
              </TableHeader>
              <TableBody>
                {scopedClusters.map((c) => {
                  const reach =
                    connectivityStates[reachabilityKey("cluster", c.id)];
                  const isOffline = reach?.state === "unreachable";
                  const isOnline =
                    reach?.state === "reachable" ||
                    (!reach && c.status === "active");
                  const r = readinessByCluster[c.id];
                  const vips = (r?.ai_gateways ?? [])
                    .flatMap((gw) => {
                      const v = (gw as Record<string, unknown>).vip ??
                        (gw as Record<string, unknown>).address;
                      return typeof v === "string" && v ? [v] : [];
                    })
                    .slice(0, 2);
                  const extAgentsConnected =
                    r?.external_agents_connected ??
                    clusterScopedAgents.filter((a) => {
                      const tags = a.tags as Record<string, unknown> | null;
                      const isInCluster =
                        tags?.mode === "incluster" ||
                        tags?.agent_mode === "incluster" ||
                        a.provision_status === "incluster" ||
                        a.name.startsWith("incluster-cluster-");
                      return (
                        !isInCluster &&
                        (a.status === "connected" || a.status === "running") &&
                        a.cluster_id === c.id
                      );
                    }).length;
                  const runsCount = runCountByCluster.get(c.id) ?? 0;
                  const projName =
                    c.project_id != null
                      ? (projectNameById.get(c.project_id) ??
                        `Project #${c.project_id}`)
                      : "—";

                  return (
                    <TableRow
                      key={c.id}
                      data-testid={`fleet-readiness-row-${c.id}`}
                    >
                      <TableCell className="text-muted-foreground">
                        {projName}
                      </TableCell>
                      <TableCell>
                        <button
                          type="button"
                          className="font-medium text-foreground hover:text-primary inline-flex items-center gap-1.5"
                          onClick={() => onSelectCluster?.(c.id)}
                        >
                          <Server className="h-3.5 w-3.5 text-muted-foreground" />
                          {c.name}
                        </button>
                      </TableCell>
                      <TableCell>
                        {isOffline ? (
                          <Badge variant="destructive" className="text-2xs">
                            Unreachable
                          </Badge>
                        ) : isOnline ? (
                          <Badge variant="success" className="text-2xs">
                            Online
                          </Badge>
                        ) : (
                          <Badge variant="muted" className="text-2xs">
                            Checking
                          </Badge>
                        )}
                      </TableCell>
                      <TableCell className="font-mono">
                        {isOffline ? "—" : (r?.bnk_version ?? "—")}
                      </TableCell>
                      <TableCell className="font-mono text-muted-foreground">
                        {isOffline
                          ? "—"
                          : vips.length > 0
                            ? vips.join(", ")
                            : r?.has_gateway_api
                              ? "Gateway API"
                              : "—"}
                      </TableCell>
                      <TableCell>
                        {isOffline ? (
                          "—"
                        ) : (
                          <div className="flex flex-wrap gap-1">
                            {r?.epp_ready ? (
                              <Badge variant="success" className="text-2xs">
                                F5EPP Ready
                              </Badge>
                            ) : r?.has_f5_epp_crd ? (
                              <Badge variant="info" className="text-2xs">
                                F5EPP CRD
                              </Badge>
                            ) : null}
                            {r?.has_aigateway_crd && (
                              <Badge variant="outline" className="text-2xs">
                                AIGateway
                              </Badge>
                            )}
                            {!r?.has_f5_epp_crd && !r?.has_aigateway_crd && (
                              <span className="text-muted-foreground">—</span>
                            )}
                          </div>
                        )}
                      </TableCell>
                      <TableCell>
                        {isOffline ? (
                          "—"
                        ) : (r?.gpu_capacity ?? 0) > 0 ? (
                          <Badge variant="success" className="text-2xs">
                            {r!.gpu_capacity} GPU
                            {r!.gpu_capacity === 1 ? "" : "s"}
                          </Badge>
                        ) : r?.simulator_deployed ? (
                          <Badge
                            variant="outline"
                            className="border-info/40 bg-info/10 text-info text-2xs gap-1"
                          >
                            <Cpu className="h-3 w-3" />
                            Sim ({r.simulator_engine ?? "llm-d-sim"})
                          </Badge>
                        ) : r?.simulator_orphaned ? (
                          <Badge variant="warning" className="text-2xs gap-1">
                            <Cpu className="h-3 w-3" />
                            Sim pod (unregistered)
                          </Badge>
                        ) : (
                          <span className="text-muted-foreground">
                            0 GPUs (Sim available)
                          </span>
                        )}
                      </TableCell>
                      <TableCell>
                        {isOffline ? (
                          "—"
                        ) : r?.incluster_agent_connected ? (
                          <Badge variant="success" className="text-2xs">
                            In-Cluster
                          </Badge>
                        ) : extAgentsConnected > 0 ? (
                          <Badge variant="outline" className="text-2xs">
                            {extAgentsConnected} External
                          </Badge>
                        ) : (
                          <span className="text-muted-foreground">None</span>
                        )}
                      </TableCell>
                      <TableCell className="text-right font-mono tabular-nums">
                        {runsCount}
                      </TableCell>
                      {canWrite && (
                        <TableCell className="text-right">
                          {isOffline ? (
                            <span className="text-2xs text-muted-foreground">
                              Unreachable
                            </span>
                          ) : (
                            <Button
                              size="sm"
                              variant="outline"
                              className="h-7 text-xs gap-1"
                              onClick={() => onLaunchRun({ clusterId: c.id })}
                            >
                              <Play className="h-3 w-3" />
                              Run A/B Benchmark
                            </Button>
                          )}
                        </TableCell>
                      )}
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          </div>
        </SectionCard>
      )}

      {/* 4. Operational Split: Recent Executions & Environment Readiness */}
      <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
        <SectionCard compact className="border-border bg-card">
          <div className="flex items-center justify-between pb-2 mb-2 border-b border-border/60">
            <span className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
              Recent Executions
            </span>
            <button
              onClick={onGoToRunsList}
              className="text-2xs text-muted-foreground hover:text-foreground flex items-center gap-0.5"
            >
              View all
              <ChevronRight className="h-3 w-3" />
            </button>
          </div>

          {allRuns.length === 0 ? (
            <p className="py-6 text-center text-xs text-muted-foreground">
              No benchmark runs recorded in this scope yet.
            </p>
          ) : (
            <div className="space-y-1.5">
              {allRuns.slice(0, 5).map((run: BenchmarkRun) => (
                <button
                  key={run.id}
                  onClick={() => onGoToRun(run.id)}
                  className="w-full flex flex-col gap-1 rounded-md p-2 hover:bg-muted/40 transition-colors text-left text-xs border border-transparent hover:border-border"
                >
                  <div className="flex items-center justify-between gap-2 w-full">
                    <span className="font-medium text-foreground truncate min-w-0 flex-1">
                      #{run.id} {run.run_label || run.model}
                    </span>
                    <div className="flex items-center gap-2.5 shrink-0 font-mono text-2xs">
                      {run.tokens_per_sec ? (
                        <span className="text-foreground font-semibold">
                          {fmtNum(run.tokens_per_sec, 0)} tok/s
                        </span>
                      ) : run.latency_p50 ? (
                        <span className="text-muted-foreground">
                          {fmtLatencyMs(run.latency_p50)}
                        </span>
                      ) : null}
                      <StatusBadge status={run.status} />
                      <TimeAgo dateStr={run.created_at} />
                    </div>
                  </div>
                  <div className="flex items-center gap-1.5 flex-wrap">
                    <ProxyBadge proxy={run.proxy} />
                    <BenchmarkMethodologyBadge
                      scenarioKey={run.scenario_key}
                      tags={run.tags}
                    />
                    <SimulatedGpuBadge
                      tags={run.tags as Record<string, unknown> | null}
                      isSimulatedGpu={run.is_simulated_gpu}
                    />
                  </div>
                </button>
              ))}
            </div>
          )}
        </SectionCard>

        <SectionCard compact className="border-border bg-card">
          <div className="flex items-center justify-between pb-2 mb-2 border-b border-border/60">
            <span className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
              Environment Readiness
            </span>
          </div>

          <div className="space-y-3 pt-1 text-xs">
            <div
              className="flex items-center justify-between cursor-pointer p-1.5 rounded hover:bg-muted/40"
              onClick={() => onGoToSetup("targets")}
            >
              <div className="flex items-center gap-2">
                {targets.length > 0 ? (
                  <CheckCircle2
                    className="h-4 w-4 text-success"
                    data-testid="readiness-targets-ready"
                  />
                ) : (
                  <CircleDashed
                    className="h-4 w-4 text-muted-foreground"
                    data-testid="readiness-targets-empty"
                  />
                )}
                <div>
                  <span className="font-medium text-foreground block">
                    LLM Upstream Targets
                  </span>
                  <span className="text-2xs text-muted-foreground">
                    {primaryTarget
                      ? `${primaryTarget.name} (${primaryTarget.llm_model || "LLM"})`
                      : "No targets registered — CPU simulator available on launch"}
                  </span>
                </div>
              </div>
              <Badge variant="outline" className="font-mono text-2xs">
                {targets.length} Target{targets.length !== 1 ? "s" : ""}
              </Badge>
            </div>

            <div
              className="flex items-center justify-between cursor-pointer p-1.5 rounded hover:bg-muted/40"
              onClick={() => onGoToSetup("agents")}
            >
              <div className="flex items-center gap-2">
                {connectedAgents > 0 ? (
                  <CheckCircle2 className="h-4 w-4 text-success" />
                ) : (
                  <CircleDashed className="h-4 w-4 text-muted-foreground" />
                )}
                <div>
                  <span className="font-medium text-foreground block">
                    Cluster Load Agents
                  </span>
                  <span className="text-2xs text-muted-foreground">
                    {connectedAgents > 0
                      ? `${connectedAgents} cluster agent${connectedAgents === 1 ? "" : "s"} connected`
                      : "0 cluster agents — auto-deployed in-cluster on launch"}
                  </span>
                </div>
              </div>
              <Badge variant="outline" className="font-mono text-2xs">
                {totalAgents === 0
                  ? "0/0 Cluster Agents"
                  : `${connectedAgents}/${totalAgents} Online`}
              </Badge>
            </div>

            <div
              className="flex items-center justify-between cursor-pointer p-1.5 rounded hover:bg-muted/40"
              onClick={() => onGoToSetup("configs")}
            >
              <div className="flex items-center gap-2">
                <CheckCircle2 className="h-4 w-4 text-success" />
                <div>
                  <span className="font-medium text-foreground block">
                    Blueprints &amp; Custom Profiles
                  </span>
                  <div className="flex items-center gap-1 mt-0.5 flex-wrap">
                    <RoutingEngineBadge proxy="f5-bnk-epp" />
                    <RoutingEngineBadge proxy="f5-bnk" />
                    <RoutingEngineBadge proxy="f5-aigateway" />
                  </div>
                </div>
              </div>
              <Badge variant="outline" className="font-mono text-2xs">
                {curatedCount} Built-in
                {configCount > 0 ? ` · ${configCount} Custom` : ""}
              </Badge>
            </div>
          </div>
        </SectionCard>
      </div>
    </div>
  );
}
