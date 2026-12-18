/**
 * Benchmark badge and presentation components.
 * Pure constants, formatting, and calculation helpers live in benchmark-constants.ts.
 */
import { cn } from "@/lib/utils";
import { Badge } from "@/components/ui/badge";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import {
  Server,
  Anchor,
  TrendingUp,
  TrendingDown,
  BrainCircuit,
  Activity,
  Cpu,
} from "lucide-react";
import {
  PROXY_LABELS,
  getRoutingEngine,
  isInferenceX,
  getRegressionStatus,
  type RegressionInput,
} from "./benchmark-constants";
import { isSimulated } from "./benchmark-labels";

// ============================================================================
// Badge Components
// ============================================================================

export { StatusBadge } from "@/components/ui/StatusBadge";

export function ProxyBadge({
  proxy,
  className,
}: {
  proxy: string;
  className?: string;
}) {
  const isF5Epp = proxy === "f5-bnk-epp";
  const isF5 = proxy.startsWith("f5-bnk");
  const label = PROXY_LABELS[proxy] || proxy;
  return (
    <Badge
      variant="outline"
      className={cn(
        "gap-1.5 text-xs whitespace-nowrap font-medium",
        isF5Epp
          ? "border-primary/40 bg-primary/10 text-primary"
          : isF5
            ? "border-warning/40 bg-warning/10 text-warning"
            : "border-border bg-muted/40 text-foreground",
        className,
      )}
    >
      <Server className="h-3 w-3 shrink-0 opacity-70" />
      {label}
    </Badge>
  );
}

export function RoutingEngineBadge({
  proxy,
  className,
}: {
  proxy: string;
  className?: string;
}) {
  const engine = getRoutingEngine(proxy);
  const isF5Epp = engine.tag === "f5-epp";
  return (
    <TooltipProvider delayDuration={150}>
      <Tooltip>
        <TooltipTrigger asChild>
          <span
            className={cn(
              "cursor-help inline-flex items-center px-1.5 py-0.5 rounded text-2xs font-medium border whitespace-nowrap transition-colors",
              isF5Epp
                ? "border-primary/30 bg-primary/10 text-primary font-semibold"
                : "border-border/60 bg-muted/50 text-muted-foreground hover:text-foreground hover:border-border",
              className,
            )}
          >
            {engine.shortLabel}
          </span>
        </TooltipTrigger>
        <TooltipContent side="top" className="text-xs max-w-xs p-2.5">
          <p className="font-semibold text-foreground mb-0.5">{engine.label}</p>
          <p className="text-muted-foreground text-2xs leading-relaxed">
            {engine.description}
          </p>
        </TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}

export function SimulatedGpuBadge({
  tags,
  isSimulatedGpu,
  className,
}: {
  tags?: Record<string, unknown> | null;
  isSimulatedGpu?: boolean | null;
  className?: string;
}) {
  if (!isSimulated(tags, isSimulatedGpu)) return null;
  const engine = String(
    tags?.simulator_engine ?? tags?.model_server ?? "llm-d-sim",
  );
  return (
    <Badge
      variant="outline"
      className={cn(
        "border-info/40 bg-info/10 text-info gap-1 text-2xs whitespace-nowrap",
        className,
      )}
      title={`Simulated GPU Timing (${engine}) — Routing & KV-Cache Behavior Validated`}
    >
      <Cpu className="h-3 w-3 shrink-0" />
      Simulated GPU
    </Badge>
  );
}

export function SimulatedGpuBanner({
  tags,
  isSimulatedGpu,
  className,
}: {
  tags?: Record<string, unknown> | null;
  isSimulatedGpu?: boolean | null;
  className?: string;
}) {
  if (!isSimulated(tags, isSimulatedGpu)) return null;
  const rawEngine = String(
    tags?.simulator_engine ?? tags?.model_server ?? "llm-d-sim",
  );
  const engineLabel =
    rawEngine === "nvidia-dynamo-mocker"
      ? "NVIDIA Dynamo Mocker v1.7.1"
      : "llm-d-inference-sim v1.1.0";
  return (
    <div
      data-testid="simulated-gpu-banner"
      className={cn(
        "flex items-start gap-2.5 rounded-lg border border-info/30 bg-info/10 px-4 py-2.5 text-xs text-foreground",
        className,
      )}
    >
      <Cpu className="h-4 w-4 text-info shrink-0 mt-0.5" />
      <div>
        <p className="font-semibold text-info">
          Simulated GPU Timing (Routing &amp; KV-Cache Behavior Validated)
        </p>
        <p className="text-muted-foreground mt-0.5">
          Served by CPU-only KV-event simulator ({engineLabel}). Prefix-cache
          routing, ZMQ KV block-hash locality, and gateway overhead are real;
          token generation cadence is simulated.
        </p>
      </div>
    </div>
  );
}

export function BenchmarkMethodologyBadge({
  scenarioKey,
  configSnapshot,
  tags,
  className,
}: {
  scenarioKey?: string | null;
  configSnapshot?: Record<string, unknown> | null;
  tags?: Record<string, string> | string[] | null;
  className?: string;
}) {
  const isInfX = isInferenceX(scenarioKey, configSnapshot, tags);
  if (isInfX) {
    return (
      <Badge
        variant="outline"
        className={cn(
          "bg-primary/10 text-foreground border-primary/30 gap-1.5 font-medium whitespace-nowrap text-2xs",
          className,
        )}
        title="InferenceX AgentX Benchmark (Agentic trace-driven evaluation with Claude Code multi-turn session trees, 128k context, and KV cache reuse)"
      >
        <BrainCircuit className="h-3 w-3 text-primary" />
        InferenceX AgentX
      </Badge>
    );
  }
  return (
    <Badge
      variant="outline"
      className={cn(
        "bg-muted/50 text-muted-foreground border-border gap-1.5 font-medium whitespace-nowrap text-2xs",
        className,
      )}
      title="AIPerf Synthetic Benchmark (Standard fixed ISL/OSL synthetic concurrency sweep)"
    >
      <Activity className="h-3 w-3 text-muted-foreground" />
      AIPerf Synthetic
    </Badge>
  );
}

export function RegressionBadge({ run }: { run: RegressionInput }) {
  const status = getRegressionStatus(run);
  if (!status || status === "neutral") return null;

  if (status === "baseline") {
    return (
      <Badge variant="info" className="gap-1">
        <Anchor className="h-3 w-3" />
        Baseline
      </Badge>
    );
  }
  if (status === "regression") {
    return (
      <Badge variant="destructive" className="gap-1">
        <TrendingDown className="h-3 w-3" />
        Regression
      </Badge>
    );
  }
  return (
    <Badge variant="success" className="gap-1">
      <TrendingUp className="h-3 w-3" />
      Improved
    </Badge>
  );
}
