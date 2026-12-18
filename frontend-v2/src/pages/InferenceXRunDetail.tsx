import { useState } from "react";
import { cn } from "@/lib/utils";
import {
  BarChart,
  Bar,
  XAxis,
  YAxis,
  CartesianGrid,
  Tooltip as RechartsTooltip,
  ResponsiveContainer,
  Legend,
  Cell,
} from "recharts";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { SectionCard } from "@/components/ui/section-card";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  BrainCircuit,
  Activity,
  Zap,
  Clock,
  Star,
  Server,
  Layers,
  Cpu,
  GitCompare,
  FileJson,
  CheckCircle2,
} from "lucide-react";
import { Tabs, TabsContent } from "@/components/ui/tabs";
import { ResourceViewTabs } from "@/components/layout/ResourceViewTabs";
import { useRole } from "@/hooks/useRole";
import { fmtDuration, fmtNum, isInferenceX } from "./benchmark-constants";
import {
  StatusBadge,
  ProxyBadge,
  RoutingEngineBadge,
  SimulatedGpuBanner,
  SimulatedGpuBadge,
} from "./benchmark-utils";
import { RoutingTable } from "./benchmark-routing";
import {
  useBenchmarkRuns,
  useSetBenchmarkRunBaseline,
  useUnsetBenchmarkRunBaseline,
} from "@/hooks/useBenchmarks";
import type {
  BenchmarkRun,
  BenchmarkRunDetail,
  LatencyStats,
  ModelServerStats,
} from "@/types";

const CHART_GRID = "hsl(var(--border))";
const CHART_TEXT = "hsl(var(--muted-foreground))";
const CHART_TOOLTIP = {
  backgroundColor: "hsl(var(--card))",
  border: "1px solid hsl(var(--border))",
  borderRadius: "0.5rem",
  color: "hsl(var(--card-foreground))",
  fontSize: "12px",
};

function fmtMsVal(v: number | null | undefined, digits = 1): string {
  return v != null && Number.isFinite(v) ? `${v.toFixed(digits)} ms` : "—";
}

interface InferenceXRunDetailProps {
  run: BenchmarkRunDetail;
  onBack?: () => void;
  onSelectRun?: (runId: number) => void;
  onCompare?: (runIds: number[]) => void;
}

export function InferenceXRunDetail({
  run,
  onBack,
  onSelectRun,
  onCompare,
}: InferenceXRunDetailProps) {
  const { isOperator: canWrite } = useRole();
  const [activeTab, setActiveTab] = useState<
    "profile" | "routing" | "config" | "raw"
  >("profile");
  const setBaseline = useSetBenchmarkRunBaseline();
  const unsetBaseline = useUnsetBenchmarkRunBaseline();

  const { data: siblingRunsData } = useBenchmarkRuns({ limit: 50 });
  const siblingRuns = (siblingRunsData?.runs ?? []).filter((r: BenchmarkRun) =>
    isInferenceX(r.scenario_key, undefined, r.tags),
  );

  const snapshot = (run.config_snapshot ?? {}) as Record<string, unknown>;
  const result = run.result_json as Record<string, unknown> | null;
  const throughput = result?.throughput as Record<string, number> | undefined;
  const aiperfMetrics = result?.aiperf_metrics as
    | Record<string, Record<string, number>>
    | undefined;
  const latency = result?.latency as LatencyStats | undefined;
  const served = result?.model_server as ModelServerStats | undefined;

  const ttft = aiperfMetrics?.ttft;
  const itl = aiperfMetrics?.itl;

  const concurrency =
    typeof snapshot.concurrency === "number"
      ? snapshot.concurrency
      : Number(snapshot.concurrency) || null;
  const variantLabel =
    run.variant_label || (concurrency != null ? `c${concurrency}` : null);
  const totalTokensPerSec =
    run.tokens_per_sec ?? throughput?.gen_tokens_per_sec ?? null;
  const overallRps = run.overall_rps ?? throughput?.overall_rps ?? null;
  const perTreeTps =
    totalTokensPerSec != null && concurrency != null && concurrency > 0
      ? totalTokensPerSec / concurrency
      : null;

  const latencyMs = (sec: number | null | undefined) =>
    sec != null ? sec * 1000 : null;
  const turnP50Ms = latencyMs(latency?.p50 ?? run.latency_p50);
  const turnP90Ms = latencyMs(latency?.p90);
  const turnP95Ms = latencyMs(latency?.p95);
  const turnP99Ms = latencyMs(latency?.p99 ?? run.latency_p99);
  const turnAvgMs = latencyMs(latency?.avg ?? latency?.mean);

  const dualPhaseData = [
    {
      metric: "P50 (Median)",
      prefill: ttft?.p50 ?? null,
      generation: itl?.p50 ?? null,
      turnTotal: turnP50Ms,
    },
    {
      metric: "P90",
      prefill: ttft?.p90 ?? null,
      generation: itl?.p90 ?? null,
      turnTotal: turnP90Ms,
    },
    {
      metric: "P95",
      prefill: ttft?.p95 ?? null,
      generation: itl?.p95 ?? null,
      turnTotal: turnP95Ms,
    },
    {
      metric: "P99 (Tail)",
      prefill: ttft?.p99 ?? null,
      generation: itl?.p99 ?? null,
      turnTotal: turnP99Ms,
    },
    {
      metric: "Mean (Avg)",
      prefill: ttft?.mean ?? ttft?.avg ?? null,
      generation: itl?.mean ?? itl?.avg ?? null,
      turnTotal: turnAvgMs,
    },
  ].filter(
    (d) => d.prefill != null || d.generation != null || d.turnTotal != null,
  );

  const itlDistributionData = [
    { name: "P50 (Median)", value: itl?.p50 ?? null, fill: "#3b82f6" },
    {
      name: "Mean (Avg)",
      value: itl?.mean ?? itl?.avg ?? null,
      fill: "#60a5fa",
    },
    { name: "P90", value: itl?.p90 ?? null, fill: "#93c5fd" },
    { name: "P95", value: itl?.p95 ?? null, fill: "#a5b4fc" },
    { name: "P99 (Tail)", value: itl?.p99 ?? null, fill: "#cbd5e1" },
  ].filter((d): d is { name: string; value: number; fill: string } => d.value != null);

  const hasSuccessCounts =
    run.successful_requests != null && run.total_requests != null;

  return (
    <div className="space-y-6">
      {onBack && (
        <div className="flex items-center justify-between">
          <Button
            variant="ghost"
            size="sm"
            onClick={onBack}
            className="text-xs text-muted-foreground hover:text-foreground gap-1.5"
          >
            ← Back to all runs
          </Button>
          <span className="text-xs text-muted-foreground">
            InferenceX AgentX Run #{run.id}
          </span>
        </div>
      )}

      <SimulatedGpuBanner
        tags={run.tags as Record<string, unknown> | null}
        isSimulatedGpu={run.is_simulated_gpu}
      />

      {/* 1. InferenceX AgentX Executive Header */}
      <div className="rounded-xl border border-border bg-card/60 backdrop-blur-sm p-6 shadow-xs">
        <div className="flex flex-col lg:flex-row lg:items-start lg:justify-between gap-6">
          <div className="space-y-3">
            <div className="flex flex-wrap items-center gap-2">
              <Badge className="bg-primary text-primary-foreground font-semibold gap-1.5 px-2.5 py-0.5 text-xs">
                <BrainCircuit className="h-3.5 w-3.5" />
                InferenceX AgentX
              </Badge>
              {variantLabel && (
                <Badge
                  variant="outline"
                  className="font-mono text-xs text-muted-foreground"
                >
                  {variantLabel} Concurrency
                </Badge>
              )}
              <ProxyBadge proxy={run.proxy} />
              <RoutingEngineBadge proxy={run.proxy} />
              <SimulatedGpuBadge
                tags={run.tags as Record<string, unknown> | null}
                isSimulatedGpu={run.is_simulated_gpu}
              />
              <StatusBadge status={run.status} />
            </div>

            <div>
              <h1 className="text-2xl font-bold tracking-tight text-foreground flex items-center gap-3 flex-wrap">
                <span>{run.cluster_name ?? "Cluster"}</span>
                <span className="text-muted-foreground font-normal">→</span>
                <span className="font-mono text-xl text-foreground">
                  {run.model}
                </span>
              </h1>
              <p className="mt-1 text-sm text-muted-foreground flex flex-wrap items-center gap-x-3 gap-y-1">
                <span>
                  Cluster:{" "}
                  <strong className="text-foreground">
                    {run.cluster_name ?? "—"}
                  </strong>
                </span>
                <span>·</span>
                <span>
                  Proxy:{" "}
                  <strong className="text-foreground">{run.proxy}</strong>
                </span>
                <span>·</span>
                <span>
                  Endpoint:{" "}
                  <code className="font-mono text-xs">{run.base_url}</code>
                </span>
                <span>·</span>
                <span>
                  Duration:{" "}
                  <strong className="text-foreground">
                    {fmtDuration(run.duration_seconds)}
                  </strong>
                </span>
              </p>
            </div>
          </div>

          <div className="flex items-center gap-2.5 self-start shrink-0">
            {onCompare && siblingRuns.length >= 2 && (
              <Button
                size="sm"
                variant="outline"
                className="gap-1.5 h-8 text-xs"
                onClick={() =>
                  onCompare([
                    run.id,
                    ...siblingRuns
                      .filter((r: BenchmarkRun) => r.id !== run.id)
                      .map((r: BenchmarkRun) => r.id),
                  ])
                }
              >
                <GitCompare className="h-3.5 w-3.5" />
                Compare Runs ({siblingRuns.length})
              </Button>
            )}

            {canWrite && run.status === "completed" && (
              <Button
                size="sm"
                variant="outline"
                className={cn(
                  "gap-1.5 h-8 text-xs",
                  run.is_baseline && "text-warning border-warning",
                )}
                onClick={() =>
                  run.is_baseline
                    ? unsetBaseline.mutate(run.id)
                    : setBaseline.mutate(run.id)
                }
              >
                <Star
                  className={cn(
                    "h-3.5 w-3.5",
                    run.is_baseline && "fill-current",
                  )}
                />
                {run.is_baseline ? "Baseline" : "Mark as baseline"}
              </Button>
            )}
          </div>
        </div>

        {/* Workload Strip */}
        <div className="mt-5 pt-4 border-t border-border grid grid-cols-2 sm:grid-cols-3 md:grid-cols-6 gap-4 text-xs">
          <div>
            <span className="text-muted-foreground block text-2xs">
              Trace Dataset
            </span>
            <span className="font-mono font-medium text-foreground truncate block">
              {String(snapshot.public_dataset || "Multi-turn trace")}
            </span>
          </div>
          <div>
            <span className="text-muted-foreground block text-2xs">
              Session Concurrency
            </span>
            <span className="font-semibold text-foreground">
              {concurrency != null ? `${concurrency} sessions` : "—"}
            </span>
          </div>
          <div>
            <span className="text-muted-foreground block text-2xs">
              Streaming Mode
            </span>
            <span className="font-medium text-foreground flex items-center gap-1">
              <CheckCircle2 className="h-3 w-3 text-primary" />
              {snapshot.streaming === false ? "Batch" : "SSE"}
            </span>
          </div>
          <div>
            <span className="text-muted-foreground block text-2xs">
              KV Cache Hit
            </span>
            <span className="font-semibold text-foreground">
              {served?.totals.hit_pct != null
                ? `${served.totals.hit_pct.toFixed(1)}%`
                : "—"}
            </span>
          </div>
          <div>
            <span className="text-muted-foreground block text-2xs">
              KV Hit Delta
            </span>
            <span className="font-semibold text-success">
              {run.kv_cache_hit_rate_delta != null
                ? `${run.kv_cache_hit_rate_delta >= 0 ? "+" : ""}${run.kv_cache_hit_rate_delta.toFixed(1)} pp`
                : "—"}
            </span>
          </div>
          <div>
            <span className="text-muted-foreground block text-2xs">
              Success Rate
            </span>
            <span className="font-medium text-foreground">
              {run.success_rate_pct != null
                ? `${run.success_rate_pct.toFixed(1)}%`
                : "—"}
            </span>
          </div>
        </div>
      </div>

      {/* 2. Core Agentic KPI Scorecards */}
      <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-5 gap-4">
        <SectionCard compact className="bg-card border-border">
          <div className="flex items-start justify-between">
            <span className="text-xs font-medium text-muted-foreground">
              Output Throughput
            </span>
            <Zap className="h-4 w-4 text-muted-foreground" />
          </div>
          <div className="mt-2">
            <div className="text-2xl font-bold tabular-nums tracking-tight text-foreground">
              {fmtNum(totalTokensPerSec, 1)}
              {totalTokensPerSec != null && (
                <span className="text-xs font-normal text-muted-foreground ml-1">
                  tok/s
                </span>
              )}
            </div>
            <p className="mt-1 text-2xs text-muted-foreground">
              {perTreeTps != null
                ? `${fmtNum(perTreeTps, 1)} tok/s per session`
                : "Measured output token rate"}
            </p>
          </div>
        </SectionCard>

        <SectionCard compact className="bg-card border-border">
          <div className="flex items-start justify-between">
            <span className="text-xs font-medium text-muted-foreground">
              Inter-Token Latency (ITL)
            </span>
            <Activity className="h-4 w-4 text-muted-foreground" />
          </div>
          <div className="mt-2">
            <div className="text-2xl font-bold tabular-nums tracking-tight text-foreground">
              {itl?.p50 != null ? itl.p50.toFixed(1) : "—"}
              {itl?.p50 != null && (
                <span className="text-xs font-normal text-muted-foreground ml-1">
                  ms P50
                </span>
              )}
            </div>
            <p className="mt-1 text-2xs text-muted-foreground">
              P95: {fmtMsVal(itl?.p95)} · P99: {fmtMsVal(itl?.p99)}
            </p>
          </div>
        </SectionCard>

        <SectionCard compact className="bg-card border-border">
          <div className="flex items-start justify-between">
            <span className="text-xs font-medium text-muted-foreground">
              Turn Completion Rate
            </span>
            <Activity className="h-4 w-4 text-muted-foreground" />
          </div>
          <div className="mt-2">
            <div className="text-2xl font-bold tabular-nums tracking-tight text-foreground">
              {fmtNum(overallRps, 1)}
              {overallRps != null && (
                <span className="text-xs font-normal text-muted-foreground ml-1">
                  turns/s
                </span>
              )}
            </div>
            <p className="mt-1 text-2xs text-muted-foreground">
              {hasSuccessCounts
                ? `${run.successful_requests}/${run.total_requests} requests completed`
                : "—"}
            </p>
          </div>
        </SectionCard>

        <SectionCard compact className="bg-card border-border">
          <div className="flex items-start justify-between">
            <span className="text-xs font-medium text-muted-foreground">
              Context Prefill (TTFT)
            </span>
            <Clock className="h-4 w-4 text-muted-foreground" />
          </div>
          <div className="mt-2">
            <div className="text-2xl font-bold tabular-nums tracking-tight text-foreground">
              {ttft?.p50 != null ? ttft.p50.toFixed(0) : "—"}
              {ttft?.p50 != null && (
                <span className="text-xs font-normal text-muted-foreground ml-1">
                  ms P50
                </span>
              )}
            </div>
            <p className="mt-1 text-2xs text-muted-foreground">
              P90: {fmtMsVal(ttft?.p90, 0)} · P95: {fmtMsVal(ttft?.p95, 0)} · P99:{" "}
              {fmtMsVal(ttft?.p99, 0)}
            </p>
          </div>
        </SectionCard>

        <SectionCard compact className="bg-card border-border">
          <div className="flex items-start justify-between">
            <span className="text-xs font-medium text-muted-foreground">
              Total Turn Latency
            </span>
            <Layers className="h-4 w-4 text-muted-foreground" />
          </div>
          <div className="mt-2">
            <div className="text-2xl font-bold tabular-nums tracking-tight text-foreground">
              {turnP50Ms != null ? turnP50Ms.toFixed(0) : "—"}
              {turnP50Ms != null && (
                <span className="text-xs font-normal text-muted-foreground ml-1">
                  ms P50
                </span>
              )}
            </div>
            <p className="mt-1 text-2xs text-muted-foreground">
              P95: {fmtMsVal(turnP95Ms, 0)} · P99: {fmtMsVal(turnP99Ms, 0)}
            </p>
          </div>
        </SectionCard>
      </div>

      {/* 3. Telemetry Charts (rendered only when real percentile data exists) */}
      {(dualPhaseData.length > 0 || itlDistributionData.length > 0) && (
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
          {dualPhaseData.length > 0 && (
            <SectionCard
              title="Dual-Phase Latency Profile: Prefill vs Generation"
              compact
            >
              <div className="h-72 w-full pt-4">
                <ResponsiveContainer width="100%" height="100%">
                  <BarChart
                    data={dualPhaseData}
                    margin={{ top: 10, right: 20, left: 0, bottom: 20 }}
                  >
                    <CartesianGrid
                      strokeDasharray="3 3"
                      stroke={CHART_GRID}
                      vertical={false}
                    />
                    <XAxis
                      dataKey="metric"
                      tick={{ fill: CHART_TEXT, fontSize: 11 }}
                    />
                    <YAxis tick={{ fill: CHART_TEXT, fontSize: 11 }} unit="ms" />
                    <RechartsTooltip contentStyle={CHART_TOOLTIP} />
                    <Legend verticalAlign="top" height={36} />
                    <Bar
                      dataKey="prefill"
                      fill="#94a3b8"
                      radius={[3, 3, 0, 0]}
                      name="TTFT (ms)"
                    />
                    <Bar
                      dataKey="generation"
                      fill="#3b82f6"
                      radius={[3, 3, 0, 0]}
                      name="ITL (ms)"
                    />
                    <Bar
                      dataKey="turnTotal"
                      fill="#475569"
                      radius={[3, 3, 0, 0]}
                      name="Turn E2E (ms)"
                    />
                  </BarChart>
                </ResponsiveContainer>
              </div>
            </SectionCard>
          )}

          {itlDistributionData.length > 0 && (
            <SectionCard
              title="Inter-Token Latency (ITL) Distribution"
              compact
            >
              <div className="h-72 w-full pt-4">
                <ResponsiveContainer width="100%" height="100%">
                  <BarChart
                    data={itlDistributionData}
                    margin={{ top: 10, right: 20, left: 0, bottom: 20 }}
                  >
                    <CartesianGrid
                      strokeDasharray="3 3"
                      stroke={CHART_GRID}
                      vertical={false}
                    />
                    <XAxis
                      dataKey="name"
                      tick={{ fill: CHART_TEXT, fontSize: 11 }}
                    />
                    <YAxis tick={{ fill: CHART_TEXT, fontSize: 11 }} unit="ms" />
                    <RechartsTooltip contentStyle={CHART_TOOLTIP} />
                    <Bar dataKey="value" radius={[4, 4, 0, 0]}>
                      {itlDistributionData.map((entry, index) => (
                        <Cell key={`cell-${index}`} fill={entry.fill} />
                      ))}
                    </Bar>
                  </BarChart>
                </ResponsiveContainer>
              </div>
            </SectionCard>
          )}
        </div>
      )}

      {/* 4. Sibling Runs Comparison Table */}
      {siblingRuns.length > 1 && (
        <SectionCard title="Sibling Trace Runs" compact>
          <div className="w-full overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Run ID</TableHead>
                  <TableHead>Proxy / Router</TableHead>
                  <TableHead>Cluster</TableHead>
                  <TableHead className="text-right">Output Tok/s</TableHead>
                  <TableHead className="text-right">Turn RPS</TableHead>
                  <TableHead className="text-right">ITL P50</TableHead>
                  <TableHead className="text-right">TTFT P50</TableHead>
                  <TableHead className="text-right">Turn P50</TableHead>
                  <TableHead className="text-right">Requests</TableHead>
                  <TableHead className="text-right">Action</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {siblingRuns.map((r: BenchmarkRun) => {
                  const isCurrent = r.id === run.id;
                  const rAny = r as BenchmarkRun & {
                    result_json?: Record<string, unknown>;
                  };
                  const rResult = rAny.result_json ?? null;
                  const rAiperf = rResult?.aiperf_metrics as
                    | Record<string, Record<string, number>>
                    | undefined;
                  const rTtft = rAiperf?.ttft?.p50 ?? null;
                  const rItl = rAiperf?.itl?.p50 ?? null;
                  const rLatency =
                    (rResult?.latency as Record<string, number> | undefined)
                      ?.p50 != null
                      ? (rResult!.latency as Record<string, number>).p50 * 1000
                      : r.latency_p50 != null
                        ? r.latency_p50 * 1000
                        : null;

                  return (
                    <TableRow
                      key={r.id}
                      className={cn(isCurrent && "bg-muted/40 font-medium")}
                    >
                      <TableCell className="font-mono text-xs">
                        <div className="flex items-center gap-1.5">
                          <span>#{r.id}</span>
                          {isCurrent && (
                            <Badge className="bg-primary text-primary-foreground text-2xs px-1.5 py-0">
                              Current
                            </Badge>
                          )}
                        </div>
                      </TableCell>
                      <TableCell>
                        <div className="flex items-center gap-2">
                          <ProxyBadge proxy={r.proxy} />
                          <RoutingEngineBadge proxy={r.proxy} />
                        </div>
                      </TableCell>
                      <TableCell className="text-xs text-muted-foreground truncate max-w-[140px]">
                        {r.cluster_name ?? "—"}
                      </TableCell>
                      <TableCell className="text-right tabular-nums font-semibold text-foreground">
                        {fmtNum(r.tokens_per_sec, 1)}
                      </TableCell>
                      <TableCell className="text-right tabular-nums">
                        {fmtNum(r.overall_rps, 1)}
                      </TableCell>
                      <TableCell className="text-right tabular-nums text-foreground">
                        {fmtMsVal(rItl, 1)}
                      </TableCell>
                      <TableCell className="text-right tabular-nums text-muted-foreground">
                        {fmtMsVal(rTtft, 0)}
                      </TableCell>
                      <TableCell className="text-right font-mono">
                        {fmtMsVal(rLatency, 0)}
                      </TableCell>
                      <TableCell className="text-right text-xs">
                        {r.total_requests != null ? (
                          <>
                            <span className="text-foreground">
                              {r.successful_requests ?? r.total_requests}
                            </span>
                            <span className="text-muted-foreground">
                              /{r.total_requests}
                            </span>
                          </>
                        ) : (
                          "—"
                        )}
                      </TableCell>
                      <TableCell className="text-right">
                        {!isCurrent && onSelectRun ? (
                          <Button
                            size="sm"
                            variant="ghost"
                            className="h-7 text-xs text-muted-foreground hover:text-foreground"
                            onClick={() => onSelectRun(r.id)}
                          >
                            View
                          </Button>
                        ) : isCurrent ? (
                          <span className="text-xs text-muted-foreground">
                            Selected
                          </span>
                        ) : null}
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          </div>
        </SectionCard>
      )}

      {/* 5. Deep Trace Config, Routing Pods, and Raw Telemetry */}
      <ResourceViewTabs
        tabs={[
          { key: "profile", label: "Trace Parameters", icon: Layers },
          { key: "routing", label: "Pod Routing & KV Cache", icon: Server },
          { key: "config", label: "Execution Arguments", icon: Cpu },
          { key: "raw", label: "Raw Payload", icon: FileJson },
        ]}
        active={activeTab}
        onChange={(v) => setActiveTab(v as typeof activeTab)}
        variant="inline"
      />

      <Tabs
        value={activeTab}
        onValueChange={(v) => setActiveTab(v as typeof activeTab)}
      >
        <TabsContent value="profile" className="mt-4 space-y-4">
          <SectionCard compact>
            <div className="grid grid-cols-1 md:grid-cols-2 gap-6 text-xs">
              <div className="space-y-2">
                <div className="flex justify-between py-1 border-b border-border/50">
                  <span className="text-muted-foreground">Dataset</span>
                  <span className="font-mono">
                    {String(snapshot.public_dataset || "—")}
                  </span>
                </div>
                <div className="flex justify-between py-1 border-b border-border/50">
                  <span className="text-muted-foreground">Endpoint</span>
                  <span className="font-mono">
                    {String(snapshot.endpoint || "/v1/chat/completions")}
                  </span>
                </div>
                <div className="flex justify-between py-1 border-b border-border/50">
                  <span className="text-muted-foreground">Random Seed</span>
                  <span className="font-mono">
                    {snapshot.random_seed != null
                      ? String(snapshot.random_seed)
                      : "—"}
                  </span>
                </div>
              </div>
              <div className="space-y-2">
                <div className="flex justify-between py-1 border-b border-border/50">
                  <span className="text-muted-foreground">Tokenizer</span>
                  <span className="font-mono">
                    {String(snapshot.tokenizer || "—")}
                  </span>
                </div>
                <div className="flex justify-between py-1 border-b border-border/50">
                  <span className="text-muted-foreground">Duration Limit</span>
                  <span>
                    {snapshot.benchmark_duration != null
                      ? `${String(snapshot.benchmark_duration)} s`
                      : "—"}
                  </span>
                </div>
                <div className="flex justify-between py-1 border-b border-border/50">
                  <span className="text-muted-foreground">
                    Server Token Count
                  </span>
                  <span>
                    {snapshot.use_server_token_count ? "Enabled" : "Disabled"}
                  </span>
                </div>
              </div>
            </div>
          </SectionCard>
        </TabsContent>

        <TabsContent value="routing" className="mt-4 space-y-4">
          <SectionCard compact>
            {served ? (
              <RoutingTable stats={served} />
            ) : (
              <div className="py-8 text-center text-sm text-muted-foreground">
                <Server className="h-8 w-8 mx-auto mb-2 opacity-50" />
                <p>No backend model-server pod telemetry recorded.</p>
              </div>
            )}
          </SectionCard>
        </TabsContent>

        <TabsContent value="config" className="mt-4 space-y-4">
          <SectionCard compact>
            <div className="overflow-x-auto">
              <Table className="text-xs font-mono">
                <TableHeader>
                  <TableRow>
                    <TableHead>Parameter</TableHead>
                    <TableHead>Configured Value</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {Object.entries(snapshot).map(([key, val]) => (
                    <TableRow key={key}>
                      <TableCell className="font-semibold text-foreground/80">
                        {key}
                      </TableCell>
                      <TableCell className="text-muted-foreground">
                        {typeof val === "object"
                          ? JSON.stringify(val)
                          : String(val)}
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </div>
          </SectionCard>
        </TabsContent>

        <TabsContent value="raw" className="mt-4 space-y-4">
          <SectionCard compact>
            <pre className="p-4 rounded-lg bg-muted/40 font-mono text-xs overflow-x-auto max-h-96 text-muted-foreground">
              {JSON.stringify(result, null, 2)}
            </pre>
          </SectionCard>
        </TabsContent>
      </Tabs>
    </div>
  );
}
